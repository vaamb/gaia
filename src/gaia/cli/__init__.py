import os

import click
import uvloop

from gaia import Engine
from gaia.cli import commands


async def main():
    """Launch Gaia"""
    from setproctitle import setproctitle

    setproctitle("gaia")

    gaia_engine = await Engine.initialize()
    await gaia_engine.run()


@click.group(invoke_without_command=True)
@click.pass_context
def cli(ctx: click.Context) -> None:
    """Welcome to GAIA, the Greenhouse Automation Intuitive App"""
    # Don't go further if a subcommand was called
    if ctx.invoked_subcommand is not None:
        return
    # Set libcamera logging level to "WARN" to avoid spurious warnings
    os.environ["LIBCAMERA_LOG_LEVELS"] = "2"

    # Patch anyio's WorkerThread to increase its max idle time
    from anyio._backends._asyncio import WorkerThread

    WorkerThread.MAX_IDLE_TIME = 60  # ty: ignore[missing-attribute]

    uvloop.run(main())


cli.add_command(commands.generate_default_configs)
cli.add_command(commands.validate_configs)
cli.add_command(commands.dump_hardware_specs)
