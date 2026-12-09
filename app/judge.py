"""扭矩配方判定：给定扭矩与某个配方版本，给出合格/不合格。"""

from __future__ import annotations

from typing import Any

from .recipes import RecipeVersion


def judge_torque(torque_nm: float, recipe: RecipeVersion) -> dict[str, Any]:
    """按指定配方版本的限值判定。

    限值为闭区间 [min_nm, max_nm]，边界值算合格（与工艺公差惯例一致）。
    """
    value = round(float(torque_nm), 3)
    ok = recipe.min_nm <= value <= recipe.max_nm
    return {
        "verdict": "PASS" if ok else "FAIL",
        "verdict_text": "合格（放行）" if ok else "不合格（拦截）",
        "torque_nm": value,
        "recipe_id": recipe.recipe_id,
        "recipe_version": recipe.version,
        "limits": {"min_nm": recipe.min_nm, "max_nm": recipe.max_nm, "unit": "N·m"},
    }
