# FreeODwiki EPUB Toolkit

从 `https://github.com/SalviaSWC/FreeODwiki` clone 源码，并压制成离线 EPUB。

## 文件

- `build_freeodwiki_epub.py`：核心构建脚本
- `build.sh`：Linux/macOS 一键脚本
- `build.ps1`：Windows PowerShell 一键脚本
- `README.md`：说明

## 功能

- 自动 clone / 更新 FreeODwiki
- Markdown 转 XHTML
- 保留目录层级
- README 作为 EPUB 第一页
- index 作为 EPUB 第二页
- 生成 EPUB3：`mimetype`、`META-INF/container.xml`、`OPS/content.opf`、`OPS/nav.xhtml`
- 修复内部链接：`.md` 到 `.xhtml`，图片资源打包进 EPUB
- 支持中文路径、URL 编码路径、锚点
- 处理 MkDocs admonition：`!!! warning`、`!!! info`、`???+ note`
- 尽量修复缺失分隔线/非标准分隔线的 Markdown 表格
- 生成报告和验证 JSON

## 依赖

需要：Git、Python 3.10+、Pandoc。

Linux 示例：

```bash
sudo apt install git python3 pandoc
```

macOS 示例：

```bash
brew install git python pandoc
```

Windows 需要安装 Git for Windows、Python 3、Pandoc。

如果使用 MoganSTEM 自带 pandoc：

```powershell
$env:PANDOC = "C:\Program Files\MoganLab\MoganSTEM-2026.2.6\bin\pandoc.exe"
```

## Linux/macOS 使用

```bash
chmod +x build.sh
./build.sh
```

输出：

```text
output/FreeODwiki.epub
output/FreeODwiki_build_report.md
output/freeodwiki_build/
```

## Windows 使用

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\build.ps1
```

指定 pandoc：

```powershell
.\build.ps1 -PandocPath "C:\Program Files\MoganLab\MoganSTEM-2026.2.6\bin\pandoc.exe"
```

## 自定义

Linux/macOS：

```bash
FREEODWIKI_SRC=FreeODwiki \
FREEODWIKI_OUT=dist \
FREEODWIKI_EPUB=FreeODwiki.custom.epub \
PANDOC=/usr/bin/pandoc \
./build.sh
```

Windows：

```powershell
.\build.ps1 -SourceDir FreeODwiki -OutDir dist -EpubName FreeODwiki.custom.epub -PandocPath "C:\path\to\pandoc.exe"
```

## 验证

构建后检查：

```bash
python3 - <<'PY'
import zipfile, json, pathlib
out = pathlib.Path('output')
print((out/'FreeODwiki.epub').exists(), (out/'FreeODwiki.epub').stat().st_size)
print(json.loads((out/'freeodwiki_build'/'epub_validation.json').read_text(encoding='utf-8'))['nav_missing_count'])
with zipfile.ZipFile(out/'FreeODwiki.epub') as z:
    names=set(z.namelist())
    print('OPS/nav.xhtml' in names, 'OPS/content.opf' in names)
PY
```

## 已知说明

源仓库里有少量旧链接/别名目标本身不存在，脚本只能修复能解析到实际文件的内部链接。

部分页面故意展示代码、模板或 Markdown 语法，所以少量 `<pre><code>` 不一定是错误。
