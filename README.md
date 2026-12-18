# VerificationCLI

我愿意让 AI 写代码。可如果每次改完，我还得把过去踩过的坑挨个试一遍，最后省下的时间又花在了验收上。

重刷土豆姐的视频后，我想做个实验。代码交给我信得过的 AI 来写。那些我已经亲手确认过、每次都得再试一遍的事，能不能也交给一套我信得过的验证系统？

比如，我希望 AI 改进文章编辑页。页面顺不顺手，我想自己体验。至于改个标题会不会又丢掉最后一段，我希望电脑每次都替我试。

[![你定下标准，AI 写代码，程序替你核对。丢了一段就交回 AI 修复，查不到结果就补验。](docs/overview.svg)](docs/overview.svg)

## 以前修过的错，能帮今天的忙吗？

VerificationCLI 可以拿一次修复前后的两份代码，试试当时留下的检查。能抓住旧错、修好后能通过，再单独跑一遍还管用，就把它留下。以后换了对话、换了写代码的人，仍能用同一个例子核对结果。

我从两个项目里挑了四次真实修复。两次能直接用当时的测试，两次还得补写或改用别的例子。再把一条旧检查拿到后来改过的代码上，它抓住了同样的漏算，却放过了另一种新错。**我可以放心让它盯住这个老问题。至于这次又改了什么，还得想想有没有新的地方值得试。**

日常让项目照常跑测试。担心 AI 连判断对错的代码也一起改了，再单独跑那份保存的检查。想核对交付范围时，可以按清单出报告。写代码、运行检查和根据结果返工，仍需由你使用的 AI 或开发者安排。

[读完这个小实验](docs/introduction.md) · [放大流程图](docs/overview.svg) · [查看四次修复的结果和用法](docs/guide.md#history) · [完整指南与局限](docs/guide.md)

## 欢迎参与

发现旧错又被放过了、正确改动被拦了，或检查太慢？欢迎[告诉我们发生了什么](https://github.com/egg666rafa/VerificationCLI/issues/new)。不写代码也能贡献一个好例子。想改文档、补测试或提交代码，请看[贡献指南](CONTRIBUTING.md)。

## 开发者命令速查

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

**可选的本地统计**

所有项目初始关闭。在目标项目的 Python 环境安装本包，进入该项目根目录。需要统计时，先授权一次，再给日常 pytest 命令加 `-p verifycli.observe`。原有测试参数照用。

```sh
python -m verifycli feedback enable . --days 30
python -m pytest -p verifycli.observe tests -q
python -m verifycli feedback summary .
```

1. **记录**。授权按当前用户的状态目录和项目绝对路径生效，子项目单独授权。插件只观察本次 pytest，会话内不会再跑一遍测试。单独运行未加载插件的 pytest 不记录。授权后 `check`、`accept`、`learn` 和 `learn-git` 各记录一次，筛选中的预期失败不会记成复发。发现命令、仅收集用例和嵌套的内部 pytest 不计。已有的强制检查仍按原命令执行。
2. **分析**。`feedback events .` 在本机列出运行编号、时间、命令类别、结果、耗时、原因分类和复核标记。`feedback summary .` 按需计算统计。相同测试连续失败计入 `repeat_failures`，失败、实际通过、再次失败才计入 `recurrence_candidates`。两次失败是否同一根因仍需核查。测试未选中或跳过不能证明恢复。改名或规则内容变化可能中断关联。机器毫秒数取自 pytest 会话或 CLI 内部计时。规则变化按同一规则路径上观测到的摘要变化计数。它们都不能换算成人工工时。
3. **分享**。`feedback preview .` 只显示汇总数字和文件摘要。确认后执行 `feedback export . --confirm SHA256 --out ../counts.json`，把 SHA256 换为刚看到的摘要。数字变化需重新预览，已有文件不会被覆盖。导出只写本地文件，由你自行决定是否分享。工具没有上传接口。

缺失必跑项、绑定测试来源变化等会产生复核线索。核验第 3 次运行确为误拦后可执行 `python -m verifycli feedback mark . --run 3 --as false-block`。仅表示复核过用 `reviewed`，撤销标记用 `clear`。只有明确标记才计为误拦。标记不会修改断言、规则、基线、退出码或原验收报告。

```sh
python -m verifycli feedback status .
python -m verifycli feedback disable .
python -m verifycli feedback purge .
```

以上命令依次用于查看、停止新增、清除本项目统计并撤权，按需选用。保留期默认为 30 天，可用 `enable . --days N` 调整到 1–365 天。过期事件在下次管理或写入时清理，没有后台进程。统计库出错会提示，原测试结果照常返回。

统计库默认位于当前用户的 `LOCALAPPDATA/verifycli`，未设置时为 `~/.local/state/verifycli`。可在运行前将 `VERIFYCLI_STATE_DIR` 设为项目外的个人本地绝对目录，例如 D 盘的私有目录。请在各次运行中使用同一个目录。库内用项目专属随机密钥计算规则与失败测试的代号，原文路径、命令参数、源码、提示词、凭据和日志不进入统计。库由本机账户权限保护。清除统计不影响单独导出的文件或原先的验收证据。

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

需要 Git。使用新虚拟环境安装测试依赖，运行[验收清单](examples/accept.json)即可检查 Ruff、pytest 和六项关键行为。

```sh
python -m pip install -e ".[test]"
verifycli accept . --plan examples/accept.json --require-coverage --timeout 420
```

只运行测试可用 `python -m pytest -q tests`。另有 [Flaskr 浏览器编辑示例](examples/flaskr/edit.py)和 [PyDash 候选](examples/pydash/cases.py)。前者需要目标项目环境、Node.js、Playwright 与 Chromium。
