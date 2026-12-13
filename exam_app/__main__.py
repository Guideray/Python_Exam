from exam_app._bootstrap import ensure_env

ensure_env("exam_app", console=False)

from exam_app.main import main  # noqa: E402

main()
