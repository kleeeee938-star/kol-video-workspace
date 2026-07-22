# KOL Video Workspace

一个可自行部署的内容工作区：管理产品 Brief、爆文素材与公式、博主蒸馏和合作项目，并在人工确认后生成脚本。

本仓库使用 [MIT License](LICENSE)。每次部署都是独立工作区：数据、账号、模型 Key、飞书授权与上传文件都只属于部署者，不会连接作者或其他人的服务器。

## 能做什么

- 产品 Brief：完整保存原文；只提取名称、品牌、型号等字段用于整洁选择。
- 爆文库：手动录入，或导入 TXT、MD、DOCX、PDF、HTML；人工审核后将有来源的爆文规律加入公式库。
- 博主库：手动录入或导入报告；可选配置 TikHub 后自动采集公开内容并蒸馏。未配置也不影响其他功能。
- 合作项目：分别选择产品、已批准博主与爆文内容公式，再生成并人工调整策略、分镜和导出文件。
- 权限：管理员、编辑、项目成员。可选设置 `APP_REGISTRATION_TOKEN` 允许成员自行注册，默认是项目成员。

## 本机启动（Docker Compose）

1. 克隆本仓库：

   ```bash
   git clone https://github.com/kleeeee938-star/kol-video-workspace.git
   cd kol-video-workspace
   ```

2. 复制配置并生成两个不同的随机值：

   ```bash
   cp .env.example .env
   ```

   设置 `APP_SETUP_TOKEN` 和 `APP_ENCRYPTION_KEY`。例如可用密码管理器生成随机字符串。不要提交 `.env`。

3. 启动：

   ```bash
   docker compose up --build
   ```

4. 打开 `http://localhost:8000`，用 `APP_SETUP_TOKEN` 创建第一位管理员。

Compose 会创建自己的 `workspace_data` 持久卷，保存路径为容器内 `/app/app/data`。停止或更新容器不会删除这个卷。

## 部署到 Railway

1. Fork 本仓库到你自己的 GitHub 账号，再在 Railway 从该仓库创建服务。
2. 在服务中添加 Volume，挂载路径填写 `/app/app/data`。
3. 在 Railway Variables 中设置至少：

   ```text
   DATA_ROOT=/app/app/data
   APP_SETUP_TOKEN=<你生成的随机值>
   APP_ENCRYPTION_KEY=<另一个随机值>
   APP_ENV=production
   ```

4. 使用 Railway 的 **Generate Domain** 或自己的域名；若要使用飞书 OAuth，再将它填入 `PUBLIC_URL`。
5. 部署成功后打开域名，创建第一位管理员。

## 可选集成

- `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`：任意 OpenAI 兼容模型服务。未配置时，录入、浏览和管理资料仍可用；调用分析或生成时会显示配置提示。
- `DASHSCOPE_API_KEY`：保留兼容读取，供已有通义千问部署使用。
- `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`PUBLIC_URL`：启用私密飞书 Docx/Wiki OAuth 导入。未配置时可以继续使用文件和粘贴导入；公开飞书链接也可按应用提示尝试导入。
- `TIKHUB_API_TOKEN`：启用自动博主公开内容采集。它是可选且可能收费；默认省额度模式、缓存复用和请求预算会降低重复请求。没有 Key 时不会自动采集。

## 怎样让别人使用

有两种不同方式：

1. **共享同一个团队工作区**：把你自己部署后的地址发给受信任的合作方，并私下提供 `APP_REGISTRATION_TOKEN`（若已配置）。他们会看到该实例中已批准的团队资产；管理员可以调整其权限。
2. **独立使用**：把这个 GitHub 仓库链接发给外部用户。对方按上面的 Docker 或 Railway 步骤自行部署，使用自己的模型、飞书和 TikHub 配置；他们的数据与密钥不会进入你的实例。

这不是由本项目作者运营的多租户 SaaS：没有公共注册、默认 API Key、遥测或后台数据同步。

## 数据与备份

- SQLite、上传文件和运行产物都位于 `/app/app/data`，不作为静态文件或公网数据库端口暴露。
- 管理员可从应用导出工作区 ZIP；导出不会包含密码哈希、登录会话、OAuth Token、LLM Key、设置口令或加密密钥。
- v1 不支持网页恢复导出包；Docker 用户可直接备份自己的持久卷。

## 本地开发

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt
.venv/Scripts/uvicorn app.main:app --port 8000 --reload
```

macOS/Linux 请将 `.venv/Scripts/` 换成 `.venv/bin/`。

## 安全提示

- 从未把真实产品资料、数据库、上传文件或 `.env` 放入公开仓库。
- 不要把你的 Token、密码、飞书密钥或 Railway 域名提交到 Git。
- 若开放同一个实例给外部协作方，请把他们视为该工作区的数据成员；需要隔离时让对方自行部署独立实例。
