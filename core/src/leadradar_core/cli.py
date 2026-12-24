import asyncio
import json
from pathlib import Path
from uuid import UUID

import leadradar_ai as ai
import typer
from leadradar_auth.schemas import UserCreate
from leadradar_auth.service import AuthService

from leadradar_core.db.session import async_session_factory, engine
from leadradar_core.modules.accounts.orgs import create_organization, ensure_default_organization
from leadradar_core.modules.config.models import (
    Service,
)
from leadradar_core.modules.config.presets import UnknownPreset, create_service_from_preset
from leadradar_core.modules.signup.service import approve_registration_request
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
        org, created = await ensure_default_organization(session)
        if created:
            typer.echo(f"Created default organization: {org.name} ({org.id})")
        else:
            typer.echo(f"Default organization already exists: {org.name}")

        # 2. Seed Default Domain & Admin and Sales Users
        auth_service = AuthService(session)
        if not await auth_service.list_domains(settings.DEFAULT_ORG_ID):
            await auth_service.replace_domains(settings.DEFAULT_ORG_ID, ["leadradar.ai"])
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
                    ),
                    check_domain=False,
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


async def _create_org(name: str) -> None:
    async with async_session_factory() as session:
        org = await create_organization(session, name)
        typer.echo(f"Organization created: {org.name} (id: {org.id})")


@app.command("create-org")
def create_org_command(
    name: str = typer.Option(..., "--name", "-n", help="Organization display name"),
) -> None:
    """Create a new empty organization account."""
    try:
        asyncio.run(_create_org(name))
    except Exception as exc:
        typer.echo(f"Error creating organization: {exc}", err=True)
        raise typer.Exit(code=1) from exc


async def _approve_signup(request_id: UUID, password: str) -> None:
    try:
        async with async_session_factory() as session:
            result = await approve_registration_request(session, request_id, password)
            typer.echo(
                f"Approved request {result.request.id}: organization '{result.org.name}' ({result.org.id}), "
                f"admin {result.user.email} ({result.user.id}), domains={result.domains}"
            )
    finally:
        await engine.dispose()


@app.command("approve-signup")
def approve_signup_command(
    request_id: str = typer.Argument(..., help="Pending registration request UUID"),
    password: str = typer.Option(
        ...,
        "--password",
        "-p",
        prompt=True,
        hide_input=True,
        help="Initial password for the organization's first admin",
    ),
) -> None:
    """Approve a pending registration request into a new organization and first admin."""
    try:
        parsed_id = UUID(request_id)
        asyncio.run(_approve_signup(parsed_id, password))
    except Exception as exc:
        typer.echo(f"Error approving signup request: {exc}", err=True)
        raise typer.Exit(code=1) from exc


if __name__ == "__main__":
    app()
