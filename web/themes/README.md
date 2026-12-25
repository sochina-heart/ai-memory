# 自定义主题

页面主题从本目录动态读取，不需要重新构建前端。内置七套默认主题：

| id | 名称 | 说明 |
| --- | --- | --- |
| `aurora` | 深空极光 | 默认浅色工作区 + 深色导航壳 |
| `apple` | 苹果清透 | 毛玻璃浅色导航、纯白卡片 |
| `ocean` | 海洋蓝调 | 海蓝工作区 + 青绿辅色 |
| `emerald` | 翡翠轻商务 | 浅玉白 + 深松绿 |
| `eyecare` | 护眼豆沙绿 | 哑光低眩光 |
| `github` | GitHub 浅色 | Primer 中性灰、直角细边 |
| `neon` | 暗夜霓虹 | 深墨底 + 青紫双色 |

## 目录约定

- `index.json`：主题清单，列出可选主题及其显示名、选择器预览色。
- `<id>.css`：主题样式文件，文件名必须与清单里的 `id` 一致；内容用 `html[data-theme='<id>']` 声明 CSS 变量。
- 页面启动时请求 `/themes/index.json`，只有选中某个主题时才加载对应的 `/themes/<id>.css`；选择结果保存在浏览器 `localStorage` 的 `ai-memory.theme`，主题文件不存在或加载失败时回退到默认主题 `aurora`。

开发模式由 Vite 直接提供本目录；正式环境由 `scripts/deploy-frontend.sh` 上传本目录的 `*.css` 与 `index.json` 到站点根目录的 `themes/`。

## 新增一个主题

1. 复制 `aurora.css`（浅色参考）或 `neon.css`（深色参考）为 `my-theme.css`。
2. 把两处 `html[data-theme='aurora']` 改成 `html[data-theme='my-theme']`，按需修改变量值；文件可直接包含全部变量，未写的变量会沿用默认回退值。
3. 在 `index.json` 的 `themes` 数组里追加一项：

```json
{
  "id": "my-theme",
  "name": "我的主题",
  "colors": ["#0f172a", "#38bdf8", "#a78bfa"]
}
```

   `colors` 是主题选择器里的三个预览小圆点（可省略）。
4. 刷新页面，在导航栏的主题选择器里选择新主题即可；不需要重新构建。

## 可用变量

主题文件只改变量与必要的主题专属样式，页面组件已经全部使用这些语义变量。常用分组：

- 页面与文字：`--bg`、`--surface`、`--surface-2`、`--surface-3`、`--card-bg`、`--ink`、`--ink-strong`、`--muted`、`--faint`
- 描边与焦点：`--line`、`--line-strong`、`--control-border`、`--control-border-hover`、`--ring`
- 强调色：`--accent`、`--accent-hover`、`--accent-soft`、`--accent-line`、`--accent-2`、`--accent-contrast`
- 状态色：`--good` / `--good-soft` / `--good-border`、`--bad` / `--bad-soft` / `--bad-border`、`--warn` / `--warn-soft` / `--warn-border`
- 按钮色：`--btn-success`、`--btn-success-hover`、`--btn-warning`、`--btn-warning-hover`、`--btn-danger`、`--btn-danger-hover`
- 导航壳：`--chrome-bg1`、`--chrome-bg2`、`--chrome-ink`、`--chrome-muted`、`--chrome-line`、`--chrome-hover`、`--chrome-active-bg`、`--chrome-active-ink`、`--chrome-border` 等
- 页面光晕、阴影、圆角、滚动条与字体：`--page-glow-1/2/3`、`--shadow-sm/md/lg`、`--radius*`、`--scroll-thumb*`、`--font-sans`、`--font-mono`

完整变量列表和当前默认值可直接参考 `aurora.css`、`neon.css` 等文件。暗色主题建议设置 `color-scheme: dark;`。
