# alice-p197.github.io

光学小黑喵 · 导航站 — https://alice-p197.github.io/

## 结构

| 路径 | 说明 |
|---|---|
| `data/hub.json` | 人工维护的配置：品牌、公众号、产品分组、仓库分类与中文名、站点文案 |
| `scripts/template.html` | 页面模板（HTML / CSS / JS，`{{TOKEN}}` 占位符） |
| `scripts/build.py` | 构建脚本：拉取 GitHub 仓库与 Releases、探测站点在线状态、渲染页面 |
| `index.html` | 产物（由 `scripts/build.py` 生成，不要手改） |
| `data/hub-data.json` | 最近一次构建的数据快照（统计 / 站点状态 / 最新发布） |
| `.github/workflows/update-hub.yml` | 每天 05:23（UTC+8）自动重建并提交；改 `data/hub.json` 或 `scripts/` 也会触发 |
| `assets/`、`favicon.png`、`analytics.js` | 静态资源（品牌图在 `assets/brand/`，公众号头像与二维码在 `assets/`） |

## 改内容

- 加 / 改产品：编辑 `data/hub.json` 的 `products`（`repo` 对应 GitHub 仓库名；官网 / 下载 / 源码按钮按仓库实时数据自动生成）
- 加 / 改站点：编辑 `data/hub.json` 的 `sites`；仓库开了 Pages 但没登记时也会自动加入
- 仓库分类：编辑 `repo_categories`（新仓库未归类时自动落到「其他」）；中文名在 `repo_titles`
- 改完 push 到 `main`，Actions 会自动重建页面

## 本地构建

```bash
GITHUB_TOKEN=... python scripts/build.py
```

只依赖 Python 3 标准库。`GITHUB_TOKEN` 用于提高 GitHub API 额度；没有 token 时也能跑，但可能触发限流。
