# 前端开发

前端基于 React、TypeScript、Vite，要求 Node.js `>= 24.14.1`。在仓库根目录执行：

```sh
npm --prefix frontend ci --engine-strict
WECHAT_API_URL=http://127.0.0.1:8765 npm --prefix frontend run dev
```

测试与生产构建（构建产物输出至 `frontend/dist`，由 FastAPI 直接托管）：

```sh
npm --prefix frontend run test:unit -- --run
npm --prefix frontend run build
```

功能与页面结构见 [功能设计](../docs/FEATURES.md)，本地运行见 [Mac 单机部署](../docs/MAC_SETUP.md)。
