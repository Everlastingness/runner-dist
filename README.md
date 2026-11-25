# twreg-public

Twitch 注册机公开代码仓库。工作流会从本仓库检出代码，在 GitHub Actions 的 Windows runner 上执行；**不需要 PAT**。

## 直接运行

1. fork 本仓库（或把它作为 template 新建仓库）。
2. Actions → **Twitch Register** → Run workflow。
3. 默认参数：`1 job × 3 线程 × 15 账号`，WARP → VPNGate/UR 随机 → 直连。

## 只复制工作流

把 `.github/workflows/register.yml` 复制到你自己的仓库 `.github/workflows/` 下即可。工作流会自己检出 `xbox-cn/twreg-public`，不需要把代码复制过去，也不需要 `PRIVATE_REPO_ACCESS_KEY`。

## Secret

**不需要任何 Secret。** 上传 token 与黑白名单 API token 均已内置，fork 或复制工作流即可直接运行。

## 黑白名单

查看（公开）：[http://194.36.85.43:8787/](http://194.36.85.43:8787/)

- VPNGate / URnetwork 分开统计
- 失败 5 次 → 48h 黑名单；成功 1 次 → 24h 白名单；白名单优先
- 节点筛选前先排除黑名单，再做测速和 Twitch 连通性检查

## 出口顺序

1. WARP
2. WARP 失败后，在 VPNGate / URnetwork 中随机选一个（各 50%）
3. 该出口初始拉取 + 一次重拉都耗尽 → 直连
4. 直连累计 5 次 5025 → 熔断当前 job

代码为本仓库当前版本；更新由维护者推送。
