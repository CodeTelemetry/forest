"""Durable repository preparation and credential-free source provenance."""
import re

from fastapi import APIRouter, Body
from sqlalchemy import select

from research.execution.repository import normalize_repository, RepositoryError
from services.worker.scheduler import enqueue, _lock_project
from .common import error, get
from .db import Session, TaskRun, asdict


router = APIRouter()


@router.post('/api/projects/{ident}/repositories/clone')
def clone_repository(ident: str, body: dict = Body(...)):
    """Validate an input and enqueue work; Git/network calls happen in a worker."""
    if set(body) - {'repository', 'request_id'}:
        error('INVALID_REPOSITORY', 'Only repository and request_id fields are accepted', 422)
    try:
        repository = normalize_repository(body.get('repository'))
    except RepositoryError as exc:
        error(exc.code, str(exc), 422)
    request_id = body.get('request_id')
    if request_id is not None and (not isinstance(request_id, str) or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', request_id)):
        error('INVALID_REQUEST_ID', 'request_id must be 1–128 letters, digits, dots, underscores, colons or hyphens', 422)
    with Session.begin() as session:
        # Reuse the scheduler's project writer lock so competing requests with
        # one ID cannot bypass the payload comparison before enqueue sees it.
        _lock_project(session, ident)
        if request_id:
            previous = session.scalar(select(TaskRun).where(
                TaskRun.project_id == ident, TaskRun.request_id == request_id))
            if previous and (previous.kind != 'repository_clone' or
                    previous.config.get('repository') != repository):
                error('REQUEST_ID_CONFLICT', 'This request ID belongs to a different submission', 409,
                      'Reuse an ID only for the same repository request, or choose a new ID.')
        return asdict(enqueue(session, ident, 'repository_clone', {'repository': repository}, request_id))


def _source_fields(value):
    """Validate a runner-recorded source and return only its public fields."""
    if not isinstance(value, dict):
        raise ValueError('Invalid source record')
    spec = normalize_repository({'url': value.get('url'), 'ref': value.get('requested_ref'),
        'directory': value.get('directory'), 'transport': value.get('transport')})
    commit = value.get('commit')
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit):
        raise ValueError('Invalid source commit')
    return {'url': spec['url'], 'requested_ref': spec['ref'], 'commit': commit,
            'directory': spec['directory'], 'transport': spec['transport']}


def acquired_source(run):
    """Return the source the runner acquired for a run, or None when unknown.

    The executor records it in the run's resource data before task code starts.
    The repository.json artifact is never read here: task code can edit, replace
    or delete it, so its content is a claim and not provenance.
    """
    resource = run.resource or {}
    recorded = resource.get('repository_source')
    if recorded is not None:
        return _source_fields(recorded)
    # Runs from before that record existed keep the runner's own value only in a
    # completed result, and only when one attempt did all the work: a resumed
    # attempt read the commit back from the artifact. The executed configuration
    # must have requested a repository, because any task can put a source in its
    # metrics. Report no source for every other older run.
    if run.status != 'completed':
        return None
    try:
        if run.kind == 'repository_clone':
            return _source_fields(run.metrics)  # This kind never runs task code.
        if (not run.config['repository'] or run.config['execution_attempt']['number'] != 1 or
                resource.get('configuration_changed_after_execution')):
            return None
        return _source_fields(run.metrics['repository_source'])
    except (KeyError, TypeError, ValueError):  # Absent or malformed in the saved row.
        return None


@router.get('/api/runs/{ident}/repository')
def repository_manifest(ident: str):
    """Expose only validated provenance fields, never credential material."""
    with Session() as session:
        run = get(session, TaskRun, ident)
        try:
            source = acquired_source(run)
        except ValueError:
            error('INVALID_REPOSITORY_MANIFEST', 'The recorded repository source is invalid', 422)
        return {'run_id': ident, 'project_id': run.project_id,
                'status': run.status, 'repository': source}
