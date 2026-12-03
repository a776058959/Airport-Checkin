# 开发者须知

本仓库的详细维护规约在 `.github/AGENTS.md`，改 `skyx-checkin.py` /
`test_skyx.py` / 工作流之前请先看那份文件。

摘要：

- 站点地址走 `BASE_URL` 环境变量，不要写死
- 入口访问逻辑走 `skyx-checkin.py` 的策略注册表（`WafStrategy` + `STRATEGIES`），
  新增分支 = 写一个策略类并注册，不要改 `pass_waf` 主干
- 判据要留否定条件，否则会把"没认出来"误当成"已经通过"
- 连续失败会自动跑 `diagnose()` 打印诊断，新增策略时请把 `explain()` 写好

用户使用说明见 [README.md](README.md)。
