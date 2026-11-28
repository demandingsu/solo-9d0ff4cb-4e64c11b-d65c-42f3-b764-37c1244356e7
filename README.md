# 小剧场节目单 API

FastAPI + SQLite 的节目单服务：录入初始顺序，按组移动连续节目，返回调序编号，
并允许单独撤回其中一笔。调序记录以「节目组 + 目标节目」的方式持久化；**当前顺序
随每次调序/撤回在同一事务里物化到 `programs.current_position`**，查询节目单、
上报已演和新增调序都直接读写当前位次，不遍历、不重放调序历史。

## 启动

```bash
docker compose up --build
```

- Swagger 交互文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>

SQLite 文件位于命名卷 `schedule-data` 的 `/data/schedule.db`，容器重建后仍在。
需要清空重新录入时执行 `docker compose down -v`。旧数据卷可直接沿用：启动时会
自动补 `current_position` 列并按历史重放一次完成迁移，调序编号、创建时间与
撤回状态都原样保留。

不用 Docker 时：

```bash
pip install -r requirements.txt
DATABASE_PATH=data/schedule.db uvicorn app.main:app --reload
```

## 在 /docs 试跑

1. `POST /programs/initialize` 录入初始顺序，例如
   `{"programs":[{"id":1,"title":"开场舞"},{"id":2,"title":"相声"},{"id":3,"title":"魔术"},{"id":4,"title":"小合唱"},{"id":5,"title":"压轴"},{"id":6,"title":"谢幕"}]}`
2. `POST /reorders` 调序：`{"program_ids":[3,4],"before_program_id":1}`，响应里的
   `reorder_id` 就是这笔调序的编号。
3. `POST /reorders/{reorder_id}/revoke` 撤回该笔；body 可省略，或传
   `{"last_performed_program_id":3}` 对本次撤回额外声明已演边界。
4. `GET /schedule?last_performed_program_id=3` 查询当前顺序与已演区间；
   `GET /reorders` 查看全部调序记录（含已撤回）及当前顺序。
5. 场务上报已演进度：`POST /performance`，body `{"last_performed_program_id":3}`。
   上报后标记会存入 SQLite，后续调序和撤回即使不带参数也会按这条边界校验。

## 规则

- 节目有固定编号；初始顺序只录入一次，重复录入返回 409。初始位次保存为
  `initial_position`，当前位次为 `current_position`。
- 调序的节目组必须是当前节目单中**连续的一段**，并按当前顺序原样给出；
  目标节目必须存在且不在组内。否则 409，`code` 为
  `group_not_contiguous` / `target_in_program_group` 等，不做任何改动。
- 已演约束：通过 `POST /performance` 上报最后一个已演完的节目，标记存入 SQLite；
  从开场到该节目的所有节目在之后每一次调序与撤回前后都必须位次不变，否则 409
  `performed_programs_would_move`，并返回会被挪动的节目编号。已演边界是前缀，
  只前进不回退：报更早的节目不会缩小已保存的保护范围。
- 调序/撤回请求里也可带 `last_performed_program_id`，它只约束这一次操作，不会
  写入标记；若已保存的标记更靠后，以更靠后的为准。
- 撤回分两步：先在写事务之外从初始顺序重放除该笔外的有效调序算出新顺序，再在
  写事务内按**最新**调序记录与已演标记复核后同时落库「撤回状态 + 新位次」。
  - 重算期间场务仍可提交新调序、上报已演；这些操作先提交，撤回会按包含它们的
    最新记录重新计算，不会覆盖已办成的操作。
  - 若某笔的节目组在重放时已不连续/内部顺序已变，返回 409
    `reorder_chain_conflict`，`reorder_id` 指向卡住的那一笔，`program_ids`
    给出该笔的节目组；
  - 若撤回后最终顺序会挪动已演节目（按已保存标记或请求中更靠后的边界），
    返回 409 `performed_programs_would_move`；
  - 失败时整个事务回滚，节目单和调序记录保持原状；
  - 若历史在重算期间反复变化，最多重算 20 次后返回 409
    `reorder_history_changed`，期间已办成的操作全部保留，重试即可。
- 调序编号由 SQLite 自增主键分配，撤回不会复用编号。

## 性能与存储

- `GET /schedule`、`POST /performance`、`POST /reorders` 只读写
  `programs`（每个节目一行，含当前位次）和 `performance_marker`，SQL 层面不出现
  `FROM reorders`，耗时与调序历史长度无关。
- 新增的辅助存储只有 `programs.current_position` 一列，行数等于节目数，不随
  调序笔数增长；`reorders` 继续保存完整历史供查询与撤回重算。
- 只有「撤回旧调序」会重放历史，且重放在写事务之外；`GET /reorders` 只按编号
  读出记录，不做重放。

## 错误格式

```json
{"detail": {"code": "reorder_chain_conflict", "message": "...", "reorder_id": 2, "program_ids": [5, 1]}}
```

错误码：`not_initialized`、`already_initialized`、`unknown_program`、
`group_not_contiguous`、`target_in_program_group`、`performed_programs_would_move`、
`reorder_chain_conflict`、`reorder_history_changed`、`reorder_not_found`、
`already_revoked`、`state_inconsistent`。

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest -q
```

覆盖初始录入与重复录入、连续/非连续节目组、目标在组内、未知节目、已演上报与
持久保护、已演边界不回退、撤回后重放、撤回导致后续调序卡住、撤回被已演保护
拦下、失败回滚、随机调序/撤回与独立参考模型比对、进程重启后顺序与撤回状态仍
一致、旧数据卷迁移、热路径 SQL 不触历史与短/长历史耗时对比、撤回重算期间并发
调序/上报先办成且撤回按最新记录复核、`/docs` 与 OpenAPI 可用。
