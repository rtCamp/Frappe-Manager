import typer
from typer_examples import install

jobs_app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich")

install(jobs_app)

from .pause import pause
from .resume import resume

jobs_app.command(name="pause")(pause)
jobs_app.command(name="resume")(resume)

__all__ = ["jobs_app"]
