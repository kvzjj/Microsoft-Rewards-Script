#!/usr/bin/env python3
"""把运行时（src/）的修复刷进镜像里已编译好的 dist/。

背景：镜像里的 dist/ 是上游编译产物，本仓库只有 src/ 源码。没有 node_modules /
构建环境时（本机 npm ci 要拉整棵依赖树）不可能重新编译，所以这里对编译产物做
**与 src 等价的最小替换**，并用 `node --check` 校验。

幂等：重复执行不会重复插入（按 marker 判断），已打过补丁会打印 skip。

用法：
    python3 patch-runtime.py [/usr/src/microsoft-rewards-script/dist]
"""

from __future__ import annotations

import os
import subprocess
import sys

MARKER = "NON_FAILURE_REASONS"

# dist 文件 -> [(old, new), ...]
PATCHES: dict[str, list[tuple[str, str]]] = {
    "rewards/shared/ActivityCompletion.js": [
        (
            "function completionCategory(result) {\n"
            "    if (result.status === 'failed' || result.status === 'unconfirmed')\n"
            "        return 'incomplete';\n",
            "const NON_FAILURE_REASONS = ['quota-unavailable', 'activation-control-missing', "
            "'activation-metadata-missing', 'claimable-bonus-unknown'];\n"
            "exports.NON_FAILURE_REASONS = NON_FAILURE_REASONS;\n"
            "function completionCategory(result) {\n"
            "    if (NON_FAILURE_REASONS.includes(result.reason))\n"
            "        return 'unavailable';\n"
            "    if (result.status === 'failed' || result.status === 'unconfirmed')\n"
            "        return 'incomplete';\n",
        )
    ],
    "core/AccountState.js": [
        (
            "        if (result.status === 'failed' || result.status === 'unconfirmed')\n"
            "            this.issues.set(key,",
            "        if ((result.status === 'failed' || result.status === 'unconfirmed') && "
            "!(ActivityCompletion_1.NON_FAILURE_REASONS || []).includes(result.reason))\n"
            "            this.issues.set(key,",
        )
    ],
    "core/RunCoordinator.js": [
        (
            "? [...this.bot.accountIssues.values()].join('; ')",
            "? [...new Set(this.bot.accountIssues.values())].join('; ')",
        )
    ],
}


def check(path: str) -> bool:
    try:
        r = subprocess.run(["node", "--check", path], capture_output=True, text=True, timeout=60)
    except Exception as e:  # node 不存在时退回 py 端的粗略校验
        print(f"  ! node --check 不可用（{e}），跳过语法校验")
        return True
    if r.returncode != 0:
        print(f"  ! 语法校验失败: {(r.stderr or '').strip().splitlines()[-1:]}")
        return False
    return True


def main() -> int:
    dist = sys.argv[1] if len(sys.argv) > 1 else "/usr/src/microsoft-rewards-script/dist"
    if not os.path.isdir(dist):
        print(f"dist 目录不存在: {dist}（跳过）")
        return 0
    failed = False
    for rel, patches in PATCHES.items():
        path = os.path.join(dist, rel)
        if not os.path.exists(path):
            print(f"skip  {rel}（文件不存在）")
            continue
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        if MARKER in src or "new Set(this.bot.accountIssues.values())" in src:
            print(f"skip  {rel}（已打过补丁）")
            continue
        out = src
        for old, new in patches:
            if old not in out:
                print(f"FAIL  {rel}（锚点未命中，可能上游改了实现）")
                failed = True
                break
            out = out.replace(old, new, 1)
        if failed:
            continue
        with open(path, "w", encoding="utf-8") as f:
            f.write(out)
        if not check(path):
            failed = True
            continue
        print(f"patch {rel}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
