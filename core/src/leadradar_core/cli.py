import asyncio
import json
from pathlib import Path
from uuid import UUID

import leadradar_ai as ai
import typer
from leadradar_auth.schemas import UserCreate
from leadradar_auth.service import AuthService

from leadradar_core.db.models import Org
from leadradar_core.db.session import async_session_factory
from leadradar_core.modules.config.models import (
    Service,
)
from leadradar_core.modules.config.presets import UnknownPreset, create_service_from_preset
from leadradar_core.settings import settings

app = typer.Typer(help="LeadRadar Core CLI")


@app.command()
def export_openapi(output_path: str = "openapi.json") -> None:
    """Export OpenAPI specification to JSON file."""
    from leadradar_core.main import create_app

    application = create_app()
    openapi_schema = application.openapi()
    Path(output_path).write_text(json.dumps(openapi_schema, indent=2), encoding="utf-8")
    typer.echo(f"OpenAPI schema successfully written to {output_path}")


async def _seed_presets(session, org_id: UUID, preset_keys: list[str]) -> dict[str, Service]:
    """Services from the leadradar-ai presets (the same definitions the AI engine is tested with)."""
    services = {}
    for key in preset_keys:
        clean_key = key.strip().lower()
        try:
            service, created = await create_service_from_preset(session, org_id, clean_key)
        except UnknownPreset:
            typer.echo(
                f"Warning: preset '{clean_key}' not recognized (available: {', '.join(ai.list_presets())})"
            )
            continue
        await session.commit()
        typer.echo(
            f"{'Created' if created else 'Kept existing'} preset service: {service.name} ({service.slug})"
        )
        services[clean_key] = service
    return services


async def _run_seed(presets: str) -> None:
    async with async_session_factory() as session:
        # 1. Seed Default Org
        org = await session.get(Org, settings.DEFAULT_ORG_ID)
        if not org:
            org = Org(
                id=settings.DEFAULT_ORG_ID,
                org_id=settings.DEFAULT_ORG_ID,
                name="LeadRadar Main Org",
            )
            session.add(org)
            await session.commit()
            typer.echo(f"Created default organization: {org.name} ({org.id})")
        else:
            typer.echo(f"Default organization already exists: {org.name}")

        # 2. Seed Admin and Sales Users
        auth_service = AuthService(session)
        default_users = [
            ("admin@leadradar.ai", "admin12345!", "LeadRadar Admin", "admin"),
            ("sales@leadradar.ai", "sales12345!", "LeadRadar Sales", "sales"),
        ]

        for email, password, full_name, role in default_users:
            existing = await auth_service.repo.get_by_email(email)
            if not existing:
                user = await auth_service.create_user(
                    UserCreate(
                        email=email,
                        password=password,
                        full_name=full_name,
                        role=role,  # type: ignore
                        org_id=settings.DEFAULT_ORG_ID,
                    )
                )
                typer.echo(f"Created user: {user.email} (role: {user.role})")
            else:
                typer.echo(f"User already exists: {email}")

        # 3. Seed Presets
        preset_list = [p.strip() for p in presets.split(",") if p.strip()]
        await _seed_presets(session, settings.DEFAULT_ORG_ID, preset_list)

        typer.echo("Seed completed successfully!")


@app.command()
def seed(
    presets: str = typer.Option(
        "intelligent_automation,cybersecurity",
        "--presets",
        help="Comma-separated list of preset services to seed",
    ),
) -> None:
    """Seed initial data: the organization, admin/sales users and preset services."""
    asyncio.run(_run_seed(presets))


if __name__ == "__main__":
    app()
