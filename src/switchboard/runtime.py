"""Compose listeners without widening the local adapter's boundary or lifecycle."""

from aiohttp import web

from .server import create_app

# Waiting calls (sb wait, git_ci_wait) hold a request open for up to 50 s. They retry, so a
# restart must not wait for them: on 2026-12-25 one kept a deploy down past its health check.
SHUTDOWN_S = 3  # aiohttp spends it twice: once waiting, once cancelling


def application(core):
    app = create_app(core)
    if core.config.public["enabled"]:
        from .public import create_app as public_app

        async def listener(_):
            runner = web.AppRunner(
                public_app(core),
                access_log=None,
                handler_cancellation=True,
                tcp_keepalive=False,
                shutdown_timeout=SHUTDOWN_S,
            )
            try:
                await runner.setup()
                await web.TCPSite(runner, "127.0.0.1", core.config.public["port"]).start()
                yield
            finally:
                await runner.cleanup()

        # Local core starts first; the public runner stops before core closes.
        app.cleanup_ctx.append(listener)
    return app


def serve(core):
    web.run_app(
        application(core),
        host="127.0.0.1",
        port=core.config.port,
        access_log=None,
        print=None,
        handler_cancellation=True,
        tcp_keepalive=False,
        shutdown_timeout=SHUTDOWN_S,
    )
