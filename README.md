# pixiv 原图下载器

按关键词搜索 pixiv 作品，按浏览量和点赞数筛选，批量下载原图到本地。
带图形界面，下载记录存 SQLite，已下载的作品会自动跳过。

## 功能

- 关键词搜索，自动翻页
- 按最低浏览量、最低点赞数筛选，不达标的作品直接跳过
- 「只要插画」可选：勾选后排除类型为漫画（manga）的作品
- 下载原图：单图作品下载一张，多图作品下载全部页面
- 去重：数据库有记录且文件确实存在的作品不再重复下载
- 自定义下载目录，设置会保存到 `config.json`，下次启动仍然生效
- 下载过程中实时显示日志，右侧显示刚下载作品的缩略图
- 元数据（作品 ID、标题、作者、页数、下载时间）存入 `pixiv.db`

## 环境要求

- Python 3.10 或更高版本（开发环境为 3.14）
- 能访问 `pixiv.net`（中国大陆需要代理，例如 Clash 混合端口 7890）
- Windows / macOS / Linux 均可，主要在 Windows 上测试

## 安装

```bash
pip install -r requirements.txt
```

依赖：

- `pixivpy3`：pixiv App API 客户端
- `requests`：下载图片
- `pillow`：界面里的缩略图预览

## 配置

在项目目录下创建 `config.json`：

```json
{
  "refresh_token": "你的 refresh_token",
  "download_dir": "D:/pixiv-downloader/downloads"
}
```

- `refresh_token`：pixiv 登录令牌，获取方法见下方「获取 refresh_token」
- `download_dir`：默认下载目录，也可以在界面里临时修改；界面里改完会写回这个文件

> **安全提醒**：`refresh_token` 等同于账号登录凭据。不要把 `config.json` 上传到 GitHub 或发给别人。项目的 `.gitignore` 已经排除了它。

## 获取 refresh_token

`refresh_token` 是程序的登录凭据，每个使用者都要用**自己的** pixiv 账号获取一份，不能共用。下面是从零开始的完整流程。

### 1. 安装 gppt

`gppt`（[get-pixivpy-token](https://github.com/eggplants/get-pixivpy-token)）是获取 token 的工具：

```bash
pip install gppt
```

如果提示找不到 `pip`，用 `python -m pip install gppt`。

### 2. 启动授权

```bash
gppt login --oauth
```

> 旧教程里的 `gppt oauth` 是旧版命令，gppt 5.x 已改成 `gppt login --oauth`。

终端会打印一个 `https://app-api.pixiv.net/web/v1/login?...` 开头的链接。先不要关终端。

### 3. 打开开发者工具

1. 复制链接到浏览器打开
2. 按 `F12` 打开开发者工具（没反应就试 `Fn + F12`、`Ctrl + Shift + I`，或右键 →「检查」）
3. 切到 **Network（网络）** 标签
4. 勾选 **Preserve log（保留日志）**
5. 在过滤框输入 `callback` 或 `code`

这一步必须在登录之前完成，否则登录跳转时的请求会被清掉，就抓不到了。

### 4. 登录 pixiv

在网页里输入 pixiv 账号密码登录。登录后页面可能白屏，或提示「是否打开 pixiv App」——这是正常的，不要关浏览器。电脑上没有 App，所以不会真的跳转。

### 5. 复制 code

从两个地方之一复制：

- **浏览器地址栏**：出现类似 `pixiv://account/login?code=xxxxxxxx&via=login` 时，复制 `code=` 和 `&` 之间的字符串
- **Network 面板**：找到名字含 `callback` 的请求，点开 → **Headers** → **Request URL**，复制其中的 `code=...`

注意要的是跳转到 callback 时带的 code，不是 pixiv 登录页自身的 code 参数。

### 6. 粘贴回终端

**code 大约 30 秒过期，复制后立刻粘贴回终端并回车。**

成功后终端会输出 refresh token，同时保存到：

```
C:\Users\你的用户名\.config\gppt\default.json
```

### 7. 填进 config.json

把拿到的 token 填到项目 `config.json` 的 `refresh_token` 字段。

### 获取 token 的常见问题

| 现象 | 处理 |
|---|---|
| `error: invalid_request` | code 过期或复制错了，重新运行 `gppt login --oauth`，从第 3 步重来 |
| Network 里找不到 callback | 登录前没有勾 Preserve log，或者 F12 开得太晚，重来 |
| 地址栏是白页、没有地址 | 白页说明已经跳转过了，回 Network 里找 callback 请求 |
| 登录时提示验证码或异常登录 | pixiv 风控，换网络（如手机热点）或稍后再试 |
| 粘贴 code 回车后卡住 | 代理没开，连不上 pixiv 接口 |

## 使用

```bash
python main.py
```

界面从上到下：

1. **关键词**：要搜索的内容，例如「猫」
2. **数量**：希望下载的作品个数
3. **最低浏览 / 最低赞**：筛选阈值，留空表示不限制
4. **下载目录**：保存位置，点「浏览…」可以选择文件夹
5. **只要插画（排除漫画）**：勾选后跳过 `type` 为 `manga` 的作品
6. **最多扫描**：最多检查多少个搜索结果，默认 1000
7. **开始**：在后台线程里执行，界面不会卡住

任务结束后日志会显示统计，例如：

```
完成：下载 12 个，跳过已下载 3 个，不达标 350 个，没有原图 2 个，共扫描 400 个
```

### 文件命名

下载的图片按以下格式保存：

```
{作品ID}_p{页码}.{扩展名}
```

例如 `152761646_p0.jpg`、`152760972_p3.png`。

### 搜索范围

程序最多检查「最多扫描」个搜索结果，默认 1000。过滤、去重、排除漫画都会消耗扫描名额。如果扫描完还没凑够数量，日志会提示，可以降低阈值、减少数量或调大「最多扫描」。

## 打包成 exe

需要先安装 PyInstaller：

```bash
pip install pyinstaller
```

在项目目录运行：

```bash
python -m PyInstaller --noconfirm --clean --onefile --windowed --name pixiv-downloader main.py
```

产物在 `dist/pixiv-downloader.exe`，约 34 MB，单文件，运行不需要 Python 环境。

**发给别人**：只需要发 `pixiv-downloader.exe` 和 `config.example.json`。对方把模板复制成 `config.json`，填入自己的 refresh_token 即可。

注意：

- 程序从 **exe 所在目录**读取 `config.json`、写入 `pixiv.db`，这两个文件要和 exe 放在一起
- `--windowed` 不显示命令行窗口；如果启动没反应，去掉这个参数重新打包，就能在控制台看到报错
- 部分杀毒软件会误报 PyInstaller 生成的 exe，需要手动允许
- `build/`、`dist/`、`*.spec` 已在 `.gitignore` 中排除，不要把 exe 提交进仓库；要分享 exe 用 GitHub Releases

## 项目结构

```
pixiv-downloader/
├── main.py            # 主程序：界面、搜索、下载、数据库
├── requirements.txt   # 依赖列表
├── config.json        # 登录令牌和下载目录（不上传）
├── pixiv.db           # 下载记录（不上传）
├── downloads/         # 下载的图片（不上传）
└── .gitignore
```

## 常见问题

**提示网络错误、连接超时**
pixiv 在中国大陆无法直连，先确认代理软件已开启，并且系统代理或环境变量指向可用端口。

**某个作品一直下载不下来**
日志里出现「没有可用的原图地址」说明该作品本身没有返回原图字段（可能已删除、私密或受限），程序会跳过并继续。

**图片下载后打不开**
pixiv 图片有防盗链，下载请求必须带 `Referer: https://www.pixiv.net/` 和浏览器 `User-Agent`。程序里已经处理，若手动下载需要自行加上。

**界面预览不显示**
确认安装了 Pillow：`pip install pillow`。没有 Pillow 时下载功能仍然可用，只是不显示缩略图。

## 免责声明

本项目仅用于个人学习和作品备份。请遵守 pixiv 的服务条款和相关版权规定，不要用于大规模抓取或商业用途。
