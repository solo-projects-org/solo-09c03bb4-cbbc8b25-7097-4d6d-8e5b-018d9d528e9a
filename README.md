# 破袋试验复核页（Flask + SQLite + Docker Compose）

分拣中心把产线两两配对，每对随机选一条线换参数（试验侧），另一条为对照侧；
每条线每天抽检 100 件并记录破袋件数。本应用提供破袋试验的复核页面：

- 导入「产线对、日期、试验/对照侧、破袋件数」（CSV 批量或表单补报/更正），SQLite 持久化；
- **只纳入同对同日两侧都已报数的完整配对日**；
- 统计量 **D = 对照侧破袋总数 − 试验侧破袋总数**（同一批有效记录）；
- 用两种交换方案分别计算**单侧精确 p 值**，尾部 `D* ≥ D_实测`，**等于实测差计入尾部**：
  1. **整对交换**：以产线对为交换单位（每对的试验/对照指派整体翻转，共 2^P 种）；
  2. **对内每天独立交换**：以每个完整配对日为交换单位（共 2^N 种，N ≤ 40×30 = 1200）；
- 自动标出 **逐日算法 p ≤ 0.05 且整对算法 p > 0.05** 的试报（页面顶部红色「试报标记」横幅）；
- 补报或更正成功后，两种 p 值用同一批有效记录立即重算；
- 没有完整配对日时显示「**无法复核**」；
- 报数必须是 **0–100 的整数**；无效补报/更正被退回（HTTP 表单返回 400 与错误说明、API 返回 400），
  **不写库、不改原记录、不改判定**，并写 `audit_log` 退回记录；
- 40 对 × 30 天规模下无需穷举交换组合：精确计数由**整数子集和动态规划**完成
  （O(n·R)，R 为差值求和范围，最大约 120 000；计数为任意精度整数，p 为精确分数）；
- **单条补报 / 更正 / 删除不重建 DP**：两套 DP 的系数数组常驻，改一笔只把旧单位的贡献
  从系数数组里逆推移除、再把新贡献加入，每套置换的计数运算次数约为**变更前后取值跨度
  的线性量级**（40×30 实测单条更正约 1.2×10⁵ 次数组运算，整段复核 ≈ 40 ms；冷启动全量
  构建 ≈ 7 s）；
- **批量补改**：连续多笔提交只入队，下一次复核按顺序增量回放，仍与全量重建逐位一致；
- **CSV 整批原子提交**：只有整批提交成功后的报数参与复核；任一写入失败则整批回滚，
  保留原报数与判定（`/api/import` 返回 500 + `rolled_back`，页面显示整批失败提示）；
- 一对产线不再有任何完整配对日时，该对作为整对交换单位退出；补齐/删除一侧会让
  配对日在两套置换中进出统计。零差单位仍计入分母（`units` / `total_count`），
  等值尾部照计；

## 快速开始（Docker Compose，带样例）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

首次启动会自动：构建镜像 → 初始化 SQLite（`./data/review.db`，bind mount 持久化）→
载入确定性样例（10 对 × 30 天完整数据 + 6 条单侧报数，共 606 条）。
样例被刻意构造成触发目标标记：**整对 p ≈ 0.241（>0.05），逐日 p ≈ 0.000314（≤0.05）**，
主页顶部会出现「试报标记」横幅。

常用操作：

```bash
docker compose logs -f          # 查看日志
docker compose down             # 停止（保留 ./data 数据库）
docker compose down -v          # 如需删除命名/挂载数据后重来（本项目用 ./data 绑定挂载）
```

端口可用 `HOST_PORT=8080 docker compose up --build` 改到 8080。
页面「导入 / 补报 / 更正」页提供：CSV 上传/粘贴、CSV 模板下载、手工补报与更正、
「重置并重新载入样例」「清空全部数据」，以及 JSON 接口示例。
也可试用 `samples/demo_import.csv`（含 1 行故意的 150 件无效报数，导入时会被逐行退回）。

## 本地直接运行（不用 Docker）

需要 Python 3.11+ 与 Flask（见 `requirements.txt`，已在 Python 3.11.2 + Flask 3.1.3 验证）：

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export DB_PATH="$PWD/data/review.db"   # 可选，默认 ./data/review.db
export SEED_SAMPLE=1                   # 空库时自动载入样例（默认开启）
python wsgi.py                         # http://localhost:8000
```

仅初始化/补载样例：`python -m app.seed`（空库才写入，重复执行安全）。

## 自测

```bash
pip install pytest
python -m pytest tests/ -q             # 150 个用例：统计正确性、Web/API、校验、流程
python scripts/selftest.py             # 21 项检查：暴力对照、端到端流程、40×30 规模与独立 DP 交叉校验
```

## CSV 格式

表头（中英文别名均可，顺序不限，UTF-8/GBK 自动识别，带 BOM 亦可）：

```csv
产线对,日期,试验或对照侧,破袋件数
P01,2026-11-01,试验,6
P01,2026-11-01,对照,8
```

- 日期：`YYYY-MM-DD`（也接受 `YYYY/MM/DD`、`YYYY.MM.DD`、`YYYYMMDD`）；
- 侧别：`试验/实验/test/treatment` 与 `对照/对照组/control/ctrl/baseline` 等；
- 破袋件数：`0..100` 的整数字面量（`12.5`、`101`、负数、非数字均判无效）；
- 唯一键 `(产线对, 日期, 侧别)`：重复导入即更正；无效行跳过并在结果中给出 CSV 行号与原因，
  不阻塞有效行。

## JSON API

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/health` | 健康检查 |
| `GET /api/analysis` | 两种精确 p 值、标记、KPI、各对贡献、未纳入单侧槽位 |
| `GET /api/pairs` / `GET /api/reports?pair=&date=&limit=` | 产线对 / 报数列表 |
| `POST /api/reports` | 单条补报/更正，JSON：`{pair_code, report_date, side, broken, note?}`；无效返回 400 |
| `POST /api/import` | JSON `{"csv_text": "..."}` 或 `multipart` 上传 `csv_file`；整批原子提交，失败返回 500 `rolled_back` |
| `DELETE /api/reports/<id>` | 删除报数（随后重算） |
| `POST /api/admin/reset` / `POST /api/admin/seed` | 清空 / 重栽样例 |

分析 JSON 中每个算法结果含 `p_exact`（约分分数）、`tail_count/total_count`（未约分原始计数）、
`p_decimal`、`significant`（按精确分数与 0.05 比较）等字段。

## 统计实现要点

对交换单位 i 的实测贡献 `d_i`（整对方案为该对完整日 `C_p−T_p` 之和；逐日方案为当日 `c−t`），
实测 `D = Σ d_i`。若集合 Q 中的单位被交换，`D* = D − 2·Σ_{i∈Q} d_i`，
故上尾（含等号）等价于 `Σ_{i∈Q} d_i ≤ 0`。用 DP `dp[s]` 统计和为 s 的子集数
（带符号权重按正/负方向分别逆序/顺序原地更新，保证 0/1 语义；零差单位折回 `2^z` 因子），
`p = (#{Q : Σ_Q d ≤ 0}) / 2^n`。小规模用 `itertools` 全符号枚举做了对照测试
（`tests/test_stats.py`，120 组随机例 + 已知边界例）。

增量部分（`app/stats.py` 的 `TailAccumulator` / `_IncrementalTail`）：

- 系数数组 `ways` 覆盖当前可达和区间 `[lo, hi]`，宽度就是取值分布的跨度；
- 加入一个单位：按方向做一次 0/1 递推（可能先把数组扩一圈）；
- 移除一个单位：对 `A = B·(1+x^d)` 做反向递推 `B[s] = A[s] − B[s−d]`，方向与正向相反，
  只读已恢复的格子；随后把系数数组裁回新跨度（边界按构造为 0）；
- 更正 = 移除旧贡献 + 加入新贡献；零差单位只在 `zero_count` 里进出，不碰系数数组；
- 一次改动的数组运算次数 = 两次遍历的跨度，与单位数无关。`services.analysis_state_stats`
  暴露 `daily_last_ops` / `pair_last_ops` / `*_span` / `*_total_ops` 供自测核对；
- 写入先提交事务，再把变更入队；复核时若增量状态与已落库报数不一致（整批回滚、
  清库重栽或外部写入），直接丢弃增量状态并全量重建，判定始终跟随已提交报数。

## 目录结构

```
app/
  stats.py        精确单侧 p 值（子集和 DP + 可增量维护的系数数组）
  validation.py   日期/侧别/整数报数解析与校验、CSV 表头别名
  db.py           SQLite 连接与 schema
  seed.py         确定性样例（10 对 × 30 天 + 单侧边距行）
  services.py     有效记录组装、分析、增量状态、CSV 整批导入、补报/更正/删除/重置
  routes.py       页面路由与 JSON API
  factory.py      Flask 工厂
  templates/      base / index（复核页）/ import（导入补报页）
  static/style.css
tests/            pytest 套件（260 例）
scripts/selftest.py  独立自测（含 40×30 规模、交叉校验、增量与整批失败）
samples/demo_import.csv
Dockerfile  docker-compose.yml  entrypoint.sh  requirements.txt  wsgi.py
```

## 已实现 / 已验证 / 未完成

### 已实现

- 完整 Flask 复核页（结论卡片、双 p 值卡片、试报标记横幅、KPI、各对贡献表、
  单侧未纳入清单、带筛选的报数记录表、更正/删除入口）与导入/补报页（CSV 上传+粘贴+模板、
  手工表单、错误退回、导入逐行错误回报、清空/重栽样例）。
- SQLite 表 `pair / report / audit_log / meta`，唯一约束与 0–100 CHECK，请求级连接。
- 两套精确单侧置换 p 值（整对 / 对内逐日），尾部含等号，精确分数输出；标记规则
  `p_day ≤ 0.05 < p_pair`；无完整配对日显示无法复核。
- 补报/更正/导入/删除后按同一有效记录集重算；**两套精确 DP 常驻并按单条变更增量维护**
  （移除旧贡献 + 加入新贡献，每套一次遍历当前求和跨度），连续多笔提交在下一次复核时按序回放；
  无效提交不落库、判定不变并留审计。
- CSV 导入按**整批原子提交**：只用整批提交成功后的报数复核；任一写入失败整批回滚，
  原报数与判定保持不变。
- 40×30 规模的 DP 方案（不枚举组合），Docker Compose 一键带样例启动与健康检查。

### 已验证（本环境实际执行）

- `python -m pytest tests/ -q` → **260 passed**（统计暴力对照、增量 DP 与全量重建逐位一致、
  API/页面/校验/流程、CSV 整批失败回滚）。
- `python scripts/selftest.py` → **27/27 PASS**；其中 40 对×30 天（1200 日单元）：
  冷启动全量构建 **约 7 s**，单条更正后的复核 **约 40 ms**（增量 1.2×10⁵ 次数组运算 vs
  全量 6.8 s），结果与全量重建逐位一致；连续 3 笔入队后一次复核同样一致；
  整批 CSV 失败后报数与判定完全不变。
- 用与 `requirements.txt` 相同的 Flask 3.1.3 / Python 3.11 直接启动 `wsgi.py` 做了真实 HTTP 验证：
  `/api/health` 200、`/` 含标记与 p 值、`/static/style.css` 200；
  multipart 上传 `samples/demo_import.csv` → 17 有效行入库、1 行 150 被逐行退回；
  表单提交 `broken=200` → 400 且显示退回说明；API 补报后 D 手工核算 133→154 与接口一致；
  重置后页面出现「无法复核」，重栽样例 p 值逐位复现（整对 247/1024≈0.241211，
  逐日≈0.000314，标记稳定）。
- `docker-compose.yml` 通过 YAML 解析、Dockerfile 关键指令与 `entrypoint.sh` 权限检查；
  `python -m app.seed` 首次写入 606 行、二次启动跳过（幂等）。

### 未完成 / 限制（如实说明）

- **本沙箱没有 `docker`/`podman`/容器守护进程**，因此未能在此环境实际
  `docker compose build && up`；镜像构建与容器内运行需在装有 Docker 的环境执行
  （应用已用同版本 Python/Flask 在宿主直接运行验证，Compose 仅做了静态校验）。
- 页面为内部复核工具，未加登录鉴权（任务未要求）；生产多用户使用时应置于内网/反向代理鉴权之后。
- 使用 Flask 内置多线程服务器（`threaded=True`），未引入 gunicorn/uwsgi；
  对本复核页的低频写入与单次秒级计算足够，高并发可在 `requirements.txt` 增加 gunicorn 并改入口。
- 样例数据为确定性合成数据（用于演示与自测），不代表真实分拣中心数据分布。
- 未做浏览器端视觉回归/截图测试；页面功能通过 Flask 测试客户端与真实 HTTP 请求验证。
