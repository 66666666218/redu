"""前端静态检查守卫(2026-10-03)。

**为什么加**:这个项目此前**完全没有前端 lint** —— 构造上只有 `vite build`,而
**构建通过 ≠ 模板正确**(未声明的变量会整页白屏,构建照样成功;见 memory)。
今天补了 `eslint-plugin-vue`,第一次跑就抓出**两个真问题**:

  1. `WechatListen.vue` 的 `<textarea>{{ rewriteText }}</textarea>` —— Vue 官方明确说
     textarea 里别用插值(渲染不出来时用户看到的是**一个空框**,而"AI 改写稿"正靠它显示);
  2. `Admin.vue` 的 `重试<3次` —— 裸 `<` 被 HTML 词法器当成**标签开头**
     (`invalid-first-character-of-tag-name`),属于未定义行为。

普通 pytest 在未安装依赖时可以跳过；正式门禁直接调用同一函数，缺依赖即失败。
"""
import pytest

from scripts.check_quality import FRONTEND, lint_frontend


@pytest.mark.skipif(not (FRONTEND / "node_modules/eslint/package.json").is_file(), reason="未安装前端依赖")
def test_frontend_passes_eslint() -> None:
    # 不通过 shell 传递参数列表，避免在 Linux 上只运行到 npx 本身。超时或启动失败不能算通过。
    lint_frontend()
