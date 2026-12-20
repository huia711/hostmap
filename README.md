# hostmap

## Search 原网址访问

在已授权的 Mac 或 Linux 评测机上运行。需要 Python 3.10 或更高版本。浏览器只使用本机固定入口，不打开原始公网域名。浏览器只使用本机固定入口，不打开原始公网域名。

```sh
curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh -s ags-auto
```

评测浏览器默认断开外网。未接入的域名会被拦截，转发异常时显示 502，不会改连真实站点。隔离只作用于当前评测浏览器，另行启动的普通浏览器不在此范围。

使用弹出的独立浏览器，从列表选择站点。入口统一是 ，页面和新标签也只走本机固定入口。浏览器不会访问原始公网域名，因此不会撞到真实站点验证码、403 或登录墙。
每站第一次打开时自动申请回合。评测完成后关闭窗口，自动清理回合。
无需 root、手填 Token、修改 hosts 或安装系统证书。未接入授权服务的机器会在启动前停止，请由评测平台管理员配置该账号。

```sh
~/.hostmap/auto/search                      # 再次打开
~/.hostmap/auto/search zhihu                # 指定单站
~/.hostmap/auto/search --check              # 无界面自检
```

自动化框架在安装目录的 Python 环境中导入 `ags_browser.search_browser`。在上下文内操作、读回与判分。无桌面的 Linux 安装后默认自检。

## Search 固定本机地址

在可信评测机上安装一次，需要 Python 3.10 或更高版本。

```sh
curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh -s ags
python3 ~/.hostmap/ags/ags.pyz --list
```

评测框架开题后通过私有管道启动客户端。浏览器打开 `http://127.0.0.1:8899/go/<站名>`。
每个站有自己的本机域名，网址中的路径与查询参数会保留。使用 `--port` 可调整端口。
原域名模式用 `--source`，在隔离的测试浏览器内配置启动时返回的域名映射和临时 CA。
安装包只含客户端和公开站名，不含实例凭据。运行时不拉取地址目录。

## 旧版地址目录模式

在评测沙盒里用源站地址（如 `https://www.zhihu.com/`）打开 web_replica 的复刻网站。

## 安装（每台评测沙盒一次，需要 root）

```sh
curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh
```

精简的 Alpine 镜像先执行 `apk add curl`（busybox 的 wget 走不了沙盒代理的 https）；缺 python3 时安装脚本会自己装。

装好后，沙盒里的浏览器直接打开源站地址即可，不用加启动参数。安装输出会列出每个站的入口地址。

## 每道题开始前（可选）

```sh
curl -s "http://127.0.0.1/__hostmap/round?episode=<回合号>&scope=<题号>"
```

不调用时，所有请求都用同一个回合。一台沙盒同一时间跑一道题；要并行就多开几台。

## 其他命令

```sh
python3 /opt/hostmap/hostmap.py check    # 逐站打开入口页自检
python3 /opt/hostmap/hostmap.py status
python3 /opt/hostmap/hostmap.py down     # 还原 /etc/hosts 和证书
```

## 不能用 root：装地址跟随程序（follow）

没有 root 就装不了上面的转发（要改 `/etc/hosts` 和证书）。这时用 follow：站点还是用自己的沙盒地址，
但程序替你盯着目录，站点换沙盒时自动跟上，你记的地址永远不变。不需要 root，不装证书，不改 `/etc/hosts`。

```sh
curl -fsSL https://raw.githubusercontent.com/huia711/hostmap/main/install.sh | sh -s follow
```

装好后会列出每个站的固定地址 `http://127.0.0.1:8899/go/<站名>`，浏览器或脚本直接打开它，会 307 跳到该站当前的沙盒地址（
地址栏随之变成沙盒地址，和不装工具时一样）。路径和参数会带上：`/go/ctrip/hotels/hotel/shanghai2?x=1`。

```sh
python3 ~/.hostmap/hostmap.py follow --status   # 进程、目录时间、各站固定地址
python3 ~/.hostmap/hostmap.py follow --once     # 不常驻：只写一次 sites.json（自己脚本读）
python3 ~/.hostmap/hostmap.py follow --stop
```

- 目录默认每 60 秒读一次（`--every`），站点换沙盒后约 3–5 分钟跟上（GitHub raw 有缓存）。读不到目录时沿用上一次的地址。
- 端口被占用就加 `--port`；只监听 127.0.0.1。
- 回合号和下面“直接用沙盒地址”一样：给沙盒地址设 `<站>_episode` cookie（名字在 `sites.json` 的 `episode_cookie`）。

## 不装工具：直接用沙盒地址

`directory.json` 的 `sites` 里每个站有 `url`（入口的沙盒地址）和 `episode_cookie`。浏览器直接打开 `url` 即可，页面里的链接都留在这个地址上。要判分时，开题前给这个地址设 HttpOnly cookie：`<episode_cookie>=<回合号>`，需要时加 `bench_scope=<题号>`。站点换沙盒后地址会变，开题前重新读一次。

## 说明

- 站点会换沙盒，`directory.json` 随之更新；转发程序每分钟读一次，自动跟上，不用重装。
- 本地根证书在这台沙盒里生成，私钥不离开这台机器。只装在评测沙盒里，不要装在日常使用的电脑上。
- 评测沙盒要能访问 `directory.json` 里的站点地址（同一沙盒平台默认可以）。
