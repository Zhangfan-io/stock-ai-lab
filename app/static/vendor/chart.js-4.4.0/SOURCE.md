# Chart.js 4.4.0（本地部署，不走 CDN）

- 来源：npm 官方发行包 `https://registry.npmjs.org/chart.js/-/chart.js-4.4.0.tgz`
- 包校验：sha1 `df843fdd9ec6bd88d7f07e2b95348d221bd2698c`；
  integrity `sha512-vQEj6d+z0dcsKLlQvbKIMYFHd3t8W/7L2vfJIbYcfyPcRx92CsHqECpueN8qVGNlKyDcr5wBrYAYKnfu/9Q1hQ==`（下载后已核对一致）
- 取用文件：`package/dist/chart.umd.js`（原样，未修改）、`package/LICENSE.md`（MIT，原样保留）
- 页面引用：`app/templates/index.html` → `/static/vendor/chart.js-4.4.0/chart.umd.js`

升级时整目录换成新版本号目录，同步改模板里的路径与本文件。
