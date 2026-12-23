# Windows 上的 AgentLab 与 PostgreSQL

适用于 Docker Desktop 的 Linux 容器和离线包 `__AGENTLAB_VERSION__`（linux/amd64）。请在 **Windows PowerShell** 中进入已完整解压的目录。脚本使用本机 Docker Desktop，不需要在 Windows 或 WSL 里另装 Python、PostgreSQL，也不需要开放数据库端口。使用组织允许的脚本执行方式。

## 升级现有 SQLite 站点

先确认当前 Docker 上下文指向现场电脑。找到旧版应用容器名，以下用 `agentlab` 举例。保留旧容器和原离线包。确认没有其他客户端、定时任务或容器正在写旧目录，待运行中的分析结束，安排停机并保留独立备份。为新卷、两个数据库的临时快照和镜像留出足够磁盘空间。

```powershell
docker context show
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
docker inspect --format '{{json .Mounts}}' agentlab
.\deploy.ps1 CheckPackage
.\deploy.ps1 Migrate -FromContainer agentlab
.\deploy.ps1 Check
```

旧容器须持久存在，且只有一个挂载，目标为 `/data`。支持 Docker 卷和 WSL 绑定目录。即使目录位于 `\\wsl.localhost\Ubuntu-24.04\home\<用户名>\agentlab_data`，也只传容器名。保持对应 WSL 发行版及 Docker Desktop 集成可用。不要把这个目录传给 PostgreSQL，也不要移动里面的文件。

如果原来用环境变量设置了密钥或自定义配置，给 Migrate 加上 `-EnvFile C:\AgentLab\runtime.env`。仅填写原有应用设置，每行一个 `AGENTLAB_NAME=value`，使用 UTF-8 无 BOM，无引号。保管好此文件，禁止上传或贴到日志中。使用原目录自动生成的密钥时，保持该项未设置。

脚本先校验并导入离线镜像，再启动独立的 PostgreSQL。准备好后停止旧应用，只读挂载旧目录，迁移业务数据和运行断点，复制附件、密钥和工作区。迁移失败时保留新卷供排查，并尝试恢复原先运行的旧容器。排查后请使用新的 `-Instance` 重试，不要删除原始目录或直接复用半成品卷。

## 验收和日常操作

默认实例名为 `agentlab-pg`，仅在本机发布 `http://127.0.0.1:18080/modeling`。端口被其他程序占用时，安装或迁移时指定 `-Port 18081`。使用自定义实例名后，后续命令都要加同一个 `-Instance`。

- 检查脚本显示应用库和断点库均为 PostgreSQL。打开原建模空间，核对数据源、表、字段、规范、历史答复和附件，完成一次保存、重启、重新打开。
- 现场连接 Cisco Secure Client 后，单独检查原 Oracle 连接和字段同步。业务源仍在 Oracle。PostgreSQL 保存 AgentLab 自己的记录和运行断点。数据库自检无法验证 VPN 或 Oracle 权限。
- 仅全新部署才执行 `.\deploy.ps1 Install`。已经有数据时先执行 Migrate。其他操作有 `Start`、`Stop`、`Restart`、`Check`。
- 验收失败需要回到原版时执行 `.\deploy.ps1 Rollback`。这会停下新站点，启动保留的旧容器。切换后在 PostgreSQL 新增或修改的记录仅保存在新卷中，无法自动合并到旧版。两套服务不要同时写入。
