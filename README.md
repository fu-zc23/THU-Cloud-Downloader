# 清华云盘批量下载工具

从[清华云盘](cloud.tsinghua.edu.cn)批量下载整个目录。网页自带的"批量下载"会把选中文件打包成 zip 且有总大小限制，本工具直接下载指定目录的所有文件和子目录。

仅依赖 Python 标准库（3.8+），无需安装任何第三方包。

## 使用

### 1. 配置 `config.json`

复制 `config.example.json` 为 `config.json`，填写：

| 字段 | 说明 |
|---|---|
| `sessionid` | 登录凭据 |
| `url` | 要下载的页面 URL |
| `out` | 本地输出目录，默认 `downloads` |
| `delay` | 文件间请求间隔秒数，默认 0.3 |

前两项的获取方式：浏览器打开要下载的目录，按 F12 选择"网络"页并刷新浏览器页面，第一个请求的网址或浏览器地址栏即 `url` 字段，cookie 中 sessionid 的值填入 `sessionid`。

![示意图](assets/img.jpg)

### 2. 运行

```
python cloud_downloader.py --list-only   # 先看文件清单
python cloud_downloader.py               # 正式下载，保存到 .\downloads\
```

## 参数

| 参数 | 说明 |
|---|---|
| `--out DIR` | 本地输出目录（覆盖 config 的 `out`） |
| `--path /a/b` | 库内起始目录（覆盖 url 中的目录） |
| `--max-files N` | 只下载前 N 个文件 |
| `--delay SEC` | 文件间请求间隔秒数 |
| `--list-only` | 只列出清单，不下载 |
| `--probe` | 只验证下载通道 |

## 断点续传与增量同步

中断后重跑同一命令即可：已存在且校验通过的文件自动跳过，未完成的从 `.part` 文件续传。云端新增文件后重跑，只会下载新增部分。
