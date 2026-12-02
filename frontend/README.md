# 前端开发

前端使用 React、TypeScript 和 Vite，运行环境为 Node 24.14.1 或更高的 24.x。以下命令从仓库根目录执行。

```sh
npm --prefix frontend ci --engine-strict
WECHAT_API_URL=http://127.0.0.1:8766 npm --prefix frontend run dev
```

开发服务器将同源 `/api` 请求转发到 `WECHAT_API_URL`，默认目标为 `http://127.0.0.1:8000`。生产构建输出到 `frontend/dist`，由 FastAPI 提供页面和 API。[Mac 运行指南](../docs/MAC_SETUP.md)

```sh
npm --prefix frontend run test:unit -- --run
npm --prefix frontend run build
cd frontend
npx playwright install chromium
npm run test:e2e
```

浏览器测试会启动独立的 FastAPI 和 Vite 进程，使用合成数据和临时 SQLite。可设置 `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH` 使用已安装的 Chromium。[交互设计](../docs/INTERACTION_DESIGN.md)
