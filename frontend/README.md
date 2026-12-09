# 前端开发

前端使用 React、TypeScript、Vite 与 Motion，运行环境为 Node 24.14.1 或更高的 24.x。以下命令从仓库根目录执行。

```sh
npm --prefix frontend ci --engine-strict
WECHAT_API_URL=http://127.0.0.1:8766 npm --prefix frontend run dev
```

开发服务器将同源 `/api` 请求转发到 `WECHAT_API_URL`。生产构建输出到 `frontend/dist`，由 FastAPI 直接托管。

```sh
npm --prefix frontend run test:unit -- --run
npm --prefix frontend run build
```

界面结构与视觉规范见 [交互设计](../docs/INTERACTION_DESIGN.md)，完整启动流程见 [Mac 运行指南](../docs/MAC_SETUP.md)。
