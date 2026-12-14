# W1 可复核规模与耦合

E2，3ea87c7，git ls-files 全遍历，排除 reports/ 下 5478 个运行产物。CSV 每路径一行，UTF-8 splitlines 含空行注释，Role 为模块名，按主要责任互斥归类。测试按 tests/ 单列，因覆盖多个模块不重复分摊。物理行不代表交付工时。

范围 | 非场景 Python | 测试 | 职责与依赖 | 风险
---|---:|---:|---|---
adapter |2784|0|adapters/ 加 agno_budget、budget_integration，依赖模型与存储扩展|高
shared |6902|0|PG、registry、上下文、预算及基础类型|高
business |3602|0|authorization、approval、effect_ledger、effects/ 模拟交易，依赖 PG|高
eval |0|0|另计 11025 行，包括 t1–t5、预检、子进程、crash、SQLite store、控制器，依赖两栈|高
tests |0|18088|夹具、回归与审计|双栈变更放大

src/ 43 文件 24313 行，非场景 13288 仅为生产候选上界，含模拟服务与实验协议，无可确认上线量。t1_runtime 混合脚本与工具，全部归 eval。Markdown 13305，配置 363（含实验 CONFIG、CI、依赖、忽略规则），其他证据 2313。独立 SQL 0，内嵌 DDL 代理值 356 行（AST 字符串常量去前空白后以 CREATE/ALTER/DROP 开头，动态片段会漏，已计入 Python）。pg.py:8–28,244–455 单组 M1–M9，另有预算、审批与 effect 升级逻辑。20 个 CREATE TABLE 位置，15 个固定 PG 名、动态隔离表模板一处、SQLite 四处，未计框架自动建表，非实库盘点。

AST ImportFrom 相对或 atlas_eval 前缀取末段与 src 文件 stem 匹配，去重 147 有向边（含延迟与条件导入，同名 init 合并，不解析动态导入）。传递闭包自达 pg.py:450 ↔ budget_schema.py:27，函数内延迟加载缓解初始化风险。两类显式 Protocol 为 adapters/base.py:33 与 effects/service.py:125。378 个非下划线函数或方法定义（含嵌套，非外部 API 数）。至少四类逻辑状态机，运行恢复、effect claim、审批、预算预留结算；以业务生命周期计，未将每个枚举算独立协议。

CSV BranchNodes 计 If/For/While/ExceptHandler/IfExp/BoolOp 节点，≥100 高、≥30 中，仅作阅读排序。budget 230、effects/service 142、t3_formal 142、t1_runtime 118、pg 105、run_registry 101。前两者分别集中结算异常与交易冲突，后者不能随预算收缩一起删。预算核心、schema 与两侧预算适配共 5237 行。