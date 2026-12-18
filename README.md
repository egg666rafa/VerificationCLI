# VerificationCLI

把一次修复留成可以再次运行的 pytest 反例。日常开发照常运行项目测试。对于容易被一起改弱的关键断言，可以额外保存一份独立反例，之后只复查这一份。

**第一次接入**

在已有 pytest 和项目依赖的 Python 3.10+ 环境中，从本仓库根目录安装。

```sh
python -m pip install .
verifycli --version
```

也可以用 `python -m verifycli`。如果目标项目使用另一个环境，在学习、回放或验收命令后加 `--python /path/to/project/python`。只对信任的项目、提交和测试执行这些命令。测试在本机运行，具有当前用户的权限。

**让一次纠错进入日常测试**

1. 把用户遇到的输入和正确结果写成普通 pytest 断言。先在错版复现，再验证修复版和等价写法。
2. 将用例加入项目 `tests/`。以后由原来的测试命令自动执行。已有回归足够时，到这里就完成了。
3. 如果项目测试与实现共用容易被改弱的比较函数，用独立的判断再做一次筛选。保留必要的输入、预期、断言和来源。

[Flaskr 正文格式](examples/flaskr/body_format.py)可以复制到 Flaskr 的 `tests/test_body_format.py`，复用它的登录和数据库夹具。[排列回归](examples/more_itertools/permutations.py)可以复制到 more-itertools 的 `tests/test_regression.py`。前者检查只改标题时是否删掉正文首尾空白，后者检查非相邻重复值有没有漏掉排列、长度为一时能否处理列表元素。

**独立保存一条反例**

例如，目标项目有两个快照 `../broken` 和 `../fixed`。出现过的错误是重复元素混在不可直接比较的值中时，60 个不同排列只返回 52 个。用本仓库的示例筛选。

```sh
verifycli learn ../broken ../fixed --standalone --cases examples/more_itertools/permutations.py --expect "Return every distinct permutation" --rule ../checks/permutations.json
verifycli check ../fixed --rule ../checks/permutations.json
verifycli check ../broken --rule ../checks/permutations.json
```

第一条命令在两个快照上分别执行候选，选出错版断言失败且修复版通过的用例，再只用入选集合复测两版。第二条应返回 `PASS`，第三条应返回 `FAIL` 并列出失败的 ID。只有能稳定复现的断言才会入选。模块导入失败、跳过、超时、未处理异常或没有稳定候选都会阻止生成规则。

把规则 JSON 和同目录的 `verify_*.py` 一起存放在被测项目外。归档包含候选文件全文，回放只选择入选测试，模块顶层代码仍会执行。用自包含的候选文件，避免引用会随项目变化的比较函数、相邻文件或外部夹具。文件摘要能发现归档变化，无法冻结它导入的模块。不要修改旧规则来消除缺项。

修复提交自带测试时，也可以从本地 Git 历史筛选。将 `FIX_COMMIT` 换成提交号。

```sh
verifycli learn-git ../app FIX_COMMIT --standalone --rule ../checks/fix.json
verifycli check ../app --rule ../checks/fix.json
```

需要单父提交和本地父版本，支持一个变更的 pytest 测试模块，要求 `conftest.py` 未改变。命令在临时 Git 归档中工作，用提交标题作为默认预期。测试依赖包内相对导入或特殊夹具时，优先保留在原项目内。

**如何读结果**

| 终端结果 | 含义 |
| --- | --- |
| `PASS` / 0 | 所选范围通过，或成功生成规则 |
| `FAIL` / 1 | 已看到明确失败，检查失败用例和日志 |
| `UNKNOWN` / 2 | 证据不足，按 `reason` 补验。不能据此放行 |
| `DRAFT` / 0 | 只生成了待核对清单 |

`scope: cases_only` 只表示独立反例的结果。项目原测仍由项目负责。把 `check` 放到原有测试之后时，保留两个步骤各自的退出码。独立回放成功默认只输出一行 JSON，`evidence` 为 `null`。需要留档就加 `--out ../reports`。失败、证据缺失和学习过程默认保存在目标项目同级的 `.verification/`。报告可能含本机路径和项目输出，分享前先检查。

**按需验收与旧规则**

```sh
verifycli accept ../app --plan ../checks/plan.json --require-coverage --out ../reports
```

适合交付时检查明确的必跑项。使用含 `pytest` 和独立 `rule` 的计划时，项目检查运行一次，规则只执行入选反例。项目失败仍会阻止整体验收，即使某条绑定行为通过。`--baseline` 可与可信报告对比，`--plan-sha256` 可核对已审查的清单。基线会要求此前测试 ID 继续存在，并复核绑定测试文件的变化。仅修改测试名或局部变量也可能触发复核。

- 旧版 `learn` 和 `learn-git` 不带 `--standalone` 时仍生成版本 1 规则，`check` 按原范围执行项目用例和历史反例。旧规则声明的必跑 ID 不会自动删减。新建独立规则使用版本 2，需要在错版和修复版重新筛选。
- 筛选和回放关闭第三方 pytest 插件自动加载并清空 `addopts`，优先从项目 `src` 和根目录导入。项目检查使用目标环境的原有选项。不要把受控回放当作项目原测。
- 工作流解析供已有集成按需使用。从源码安装 `python -m pip install ".[workflow]"` 后，可用 `verifycli discover ../app --rule ../checks/fix.json --plan ../checks/draft.json` 生成草稿。核对识别到的命令、遗漏项、环境差异和测试 ID 后再用 `accept`。构建和跨平台检查交给项目原 CI。

**验证本仓库**

需要 Git。使用新虚拟环境安装测试依赖，运行[验收清单](examples/accept.json)即可检查 Ruff、pytest 和四项关键行为。

```sh
python -m pip install -e ".[test]"
verifycli accept . --plan examples/accept.json --require-coverage --timeout 420
```

只运行测试可用 `python -m pytest -q tests`。另有 [Flaskr 浏览器编辑示例](examples/flaskr/edit.py)和 [PyDash 候选](examples/pydash/cases.py)。前者需要目标项目环境、Node.js、Playwright 与 Chromium。
