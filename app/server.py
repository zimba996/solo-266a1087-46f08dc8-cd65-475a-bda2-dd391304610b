"""Flask 返检/复核服务。

同一个进程内挂载 InspectorRuntime（inotify 检验线程 + ReviewManager），
页面与 API 只是这个原进程的控制面：
  GET  /                 返检页（录入工件号 + 实测扭矩）
  GET  /review           复核控制台（启动/暂停/继续 + 名单 + 读取记录计数）
  GET  /recipes          多版配方与发布页
  GET  /api/health       进程/监听器/复核状态
  GET  /api/recipes      配方时间线
  POST /api/recipes/publish  发布新版本（立即生效，旧版保留）
  POST /api/recheck      返检判定（按当前生效配方，并写入历史记录）
  GET  /api/records      历史判定记录
  GET  /api/review/status
  POST /api/review/start|pause|resume
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from .config import Config
from .inspector import InspectorRuntime
from .recipes import RecipeError


def create_app(runtime: InspectorRuntime | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.json.ensure_ascii = False
    app.config["JSON_SORT_KEYS"] = False

    if runtime is None:
        cfg = Config.from_env()
        runtime = InspectorRuntime(cfg.data_dir, review_step_delay=cfg.review_step_delay)
    app.extensions["runtime"] = runtime

    def rt() -> InspectorRuntime:
        return app.extensions["runtime"]

    # ---------------- 页面 ----------------
    @app.get("/")
    def page_recheck():
        return render_template("recheck.html", active_page="recheck")

    @app.get("/review")
    def page_review():
        return render_template("review.html", active_page="review")

    @app.get("/recipes")
    def page_recipes():
        return render_template("recipes.html", active_page="recipes")

    # ---------------- 系统/状态 ----------------
    @app.get("/api/health")
    def api_health():
        return jsonify(rt().status())

    # ---------------- 配方 ----------------
    @app.get("/api/recipes")
    def api_recipes():
        return jsonify(rt().store.timeline())

    @app.post("/api/recipes/publish")
    def api_publish_recipe():
        body: dict[str, Any] = request.get_json(silent=True) or {}
        version_text = str(body.get("version", "")).strip()
        try:
            version = rt().store.publish(
                version=body.get("version", ""),
                min_nm=body.get("min_nm"),
                max_nm=body.get("max_nm"),
                effective_at=body.get("effective_at") or None,
                note=body.get("note", ""),
                target_nm=body.get("target_nm"),
            )
        except (RecipeError, TypeError, ValueError) as exc:
            # 输入/重复版本/时间格式等业务校验错误：400，不触及磁盘与现行版。
            return jsonify({"ok": False, "error": str(exc)}), 400
        except OSError as exc:
            # 写盘失败（慢盘/ENOSPC/EIO/权限等）：publish 尚未提交内存，
            # 现行版与版本列表不变；返回结构化失败，页面据此提示并允许同版号重试。
            app.logger.warning("recipe publish write failed version=%s: %s", version_text, exc)
            current = rt().store.current()
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": (
                            f"配方写盘失败，本次发布未生效：{exc}。"
                            f"现行版本仍为 {current.version}，版本列表未改变；"
                            f"故障解除后可在同一进程用版本号 {version_text or '（原版本号）'} 重试。"
                        ),
                        "current_version": current.version,
                        "failed_version": version_text,
                        "retry_same_version": True,
                    }
                ),
                500,
            )
        return jsonify(
            {
                "ok": True,
                "published": version.to_dict(),
                "timeline": rt().store.timeline(),
            }
        )

    # ---------------- 返检 ----------------
    @app.post("/api/recheck")
    def api_recheck():
        body = request.get_json(silent=True) or {}
        workpiece_id = str(body.get("workpiece_id", "")).strip()
        if not workpiece_id:
            return jsonify({"ok": False, "error": "请输入工件号"}), 400
        try:
            torque = float(body.get("torque_nm"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "请输入有效的实测扭矩数值"}), 400
        if torque < 0 or torque > 100000:
            return jsonify({"ok": False, "error": "扭矩数值超出合理范围"}), 400

        record = rt().ingest(
            workpiece_id=workpiece_id,
            torque_nm=torque,
            source="recheck-page",
        )
        history = rt().records.find_by_workpiece(workpiece_id, limit=10)
        return jsonify(
            {
                "ok": True,
                "record": record,
                "judgment": record["judgment"],
                "recipe_effective_at": record["recipe_effective_at"],
                "history": history,
            }
        )

    # ---------------- 历史记录 ----------------
    @app.get("/api/records")
    def api_records():
        limit = min(int(request.args.get("limit", 50)), 500)
        wid = request.args.get("workpiece_id")
        if wid:
            items = rt().records.find_by_workpiece(wid, limit=limit)
        else:
            items = rt().records.tail(limit=limit)
        total, complete = rt().records.read_complete()
        return jsonify({"ok": True, "total_lines_or_records": len(total), "complete_records": complete, "records": items})

    # ---------------- 复核控制 ----------------
    @app.get("/api/review/status")
    def api_review_status():
        return jsonify({"ok": True, "review": rt().review.status_dict()})

    @app.post("/api/review/start")
    def api_review_start():
        session = rt().review.start()
        return jsonify({"ok": True, "review": session.to_dict()})

    @app.post("/api/review/pause")
    def api_review_pause():
        return jsonify({"ok": True, "review": rt().review.pause()})

    @app.post("/api/review/resume")
    def api_review_resume():
        return jsonify({"ok": True, "review": rt().review.resume()})

    return app


def main() -> None:
    cfg = Config.from_env()
    runtime = InspectorRuntime(cfg.data_dir, review_step_delay=cfg.review_step_delay)
    runtime.start()
    app = create_app(runtime)
    print(
        f"[server] 扭矩返检系统启动: http://{cfg.host}:{cfg.port}  "
        f"data_dir={cfg.data_dir}  inbox={runtime.inbox}",
        flush=True,
    )
    try:
        # threaded=True：复核扫描在独立线程，inotify 也在独立线程；
        # 关闭 reloader，避免双进程/双 watcher。
        app.run(host=cfg.host, port=cfg.port, threaded=True, use_reloader=False)
    finally:
        runtime.stop()


if __name__ == "__main__":
    main()
