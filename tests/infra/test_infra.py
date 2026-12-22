"""Checks that the OpenTofu configurations in infra/gcp and infra/aws stay formatted and in step with compose and the code.

No region is built in: no variable has a default for a region or a location,
no region name is written in the infrastructure, the deploy scripts or the
workflows, and the Google Cloud bootstrap refuses to run without a project and
a region.

The topic, subscription and receipts store names (and, on Google Cloud, the
retry backoffs) the infrastructure creates in production must be the ones
docker-compose.yml gives the emulators and the services, so a default changed
on one side only fails here. The secret names must be the ones the code reads:
the sender token prefix of receiver/auth.py and the two key rings of
processor/keys.py.

Across the two clouds the dead-letter names, the delivery attempts before a
message is dead-lettered, the queue age alert threshold and the identity names
must agree, and the Postgres versions must be the compose one. On AWS each
role is trusted by the service that runs it (Lambda for the receiver, ECS tasks
for the processor and the migrations, EventBridge Scheduler for the scheduled
tasks), with the confused deputy conditions where that service supports them.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import auth
from processor import keys

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infra"

DIGEST = "sha256:" + "0" * 64

CLOUDS = {
    "gcp": {
        "required_vars": {"project_id": "test-project", "region": "test-region1"},
        "shared_defaults": {
            "firestore_collection": "FIRESTORE_COLLECTION",
            "pubsub_topic": "PUBSUB_TOPIC",
            "pubsub_subscription": "PUBSUB_SUBSCRIPTION",
            "pubsub_retry_min_backoff_seconds": "PUBSUB_RETRY_MIN_BACKOFF_SECONDS",
            "pubsub_retry_max_backoff_seconds": "PUBSUB_RETRY_MAX_BACKOFF_SECONDS",
        },
        "secret_names": {
            "sender_token_secret_prefix": auth.TOKEN_SECRET_PREFIX + "--",
            "identifier_encryption_keyring_secret_id": keys.ENCRYPTION_KEYRING,
            "identifier_blind_index_keyring_secret_id": keys.BLIND_INDEX_KEYRING,
        },
    },
    "gcp/services": {
        "required_vars": {
            "project_id": "test-project",
            "region": "test-region1",
            "state_bucket": "test-bucket",
            "image_tag": "0123456789ab",
        },
        "shared_defaults": {"firestore_collection": "FIRESTORE_COLLECTION"},
        "secret_names": {},
    },
    "aws": {
        "required_vars": {"account_id": "123456789012", "region": "xx-test-1"},
        "shared_defaults": {
            "sns_topic": ("PUBSUB_TOPIC", "SNS_TOPIC"),
            "sqs_queue": ("PUBSUB_SUBSCRIPTION", "SQS_QUEUE"),
            "dynamodb_table": ("FIRESTORE_COLLECTION", "DYNAMODB_TABLE"),
            "sqs_visibility_timeout_seconds": "SQS_VISIBILITY_TIMEOUT_SECONDS",
            "sqs_dead_letter_queue": "SQS_DEAD_LETTER_QUEUE",
            "sqs_max_receive_count": "SQS_MAX_RECEIVE_COUNT",
        },
        "secret_names": {
            "sender_token_secret_prefix": auth.TOKEN_SECRET_PREFIX + "--",
            "identifier_encryption_keyring_secret_name": keys.ENCRYPTION_KEYRING,
            "identifier_blind_index_keyring_secret_name": keys.BLIND_INDEX_KEYRING,
        },
    },
    "aws/services": {
        "required_vars": {
            "account_id": "123456789012",
            "region": "xx-test-1",
            "state_bucket": "test-bucket",
            "image_digests": '{receiver = "%s", processor = "%s", reprocessor = "%s"}' % (DIGEST, DIGEST, DIGEST),
        },
        "shared_defaults": {},
        "secret_names": {},
    },
    "aws/migration": {
        "required_vars": {
            "account_id": "123456789012",
            "region": "xx-test-1",
            "state_bucket": "test-bucket",
            "image_digest": DIGEST,
        },
        "shared_defaults": {},
        "secret_names": {},
    },
}


def tofu_defaults(tofu: str, cloud: str, names: list[str], tmp_path: Path) -> dict[str, str]:
    """Evaluate infra/<cloud>/variables.tf defaults with tofu console in an isolated directory."""
    return tofu_expressions(tofu, cloud, {name: "var.%s" % name for name in names}, tmp_path)


def tofu_expressions(tofu: str, cloud: str, expressions: dict[str, str], tmp_path: Path) -> dict[str, str]:
    """Evaluate expressions over the infra/<cloud>/variables.tf defaults with tofu console, as strings by key."""
    shutil.copy(INFRA / cloud / "variables.tf", tmp_path / "variables.tf")
    expression = "jsonencode({%s})" % ", ".join("%s = %s" % item for item in sorted(expressions.items()))
    required = [
        arg
        for name, value in CLOUDS[cloud]["required_vars"].items()
        for arg in ("-var", "%s=%s" % (name, value))
    ]
    result = subprocess.run(
        [tofu, "console", "-no-color", *required],
        input=expression,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        check=False,
    )
    assert result.returncode == 0, "tofu console failed: %s" % result.stderr
    encoded = result.stdout.strip().splitlines()[-1]
    return {k: str(v) for k, v in json.loads(json.loads(encoded)).items()}


def compose_services() -> dict[str, dict]:
    """Return every service of docker-compose.yml by name, the aws profile included, resolved with an empty environment."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker is not installed")
    result = subprocess.run(
        [docker, "compose", "--env-file", os.devnull, "--profile", "aws", "config", "--format", "json"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent"},
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("docker compose config is unavailable: %s" % result.stderr)
    return json.loads(result.stdout)["services"]


def compose_environment() -> list[str]:
    """Return every environment entry of docker-compose.yml, the aws profile included, resolved with an empty environment."""
    return [
        "%s=%s" % (key, value)
        for service in compose_services().values()
        for key, value in service.get("environment", {}).items()
    ]


def test_every_compose_service_has_a_healthcheck() -> None:
    """Every long-running compose service, the aws profile's emulators and services included, declares a healthcheck.

    A one-shot job (restart "no", such as setup) exits when done, so it has
    none: services that need it wait on service_completed_successfully.
    """
    services = compose_services()
    assert {"moto", "dynamodb-local", "receiver-aws", "processor-aws", "setup"} <= set(services)
    long_running = {name: service for name, service in services.items() if service.get("restart") != "no"}
    assert set(services) - set(long_running) == {"setup"}
    missing = sorted(name for name, service in long_running.items() if not service.get("healthcheck"))
    assert not missing, "compose services without a healthcheck: %s" % missing


def test_services_that_read_postgres_wait_for_setup() -> None:
    """The processors start only after the setup job has migrated the database and registered the demo project."""
    services = compose_services()
    for name in ("processor", "processor-aws"):
        assert services[name]["depends_on"]["setup"]["condition"] == "service_completed_successfully", name


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_infra_defaults_match_compose(cloud: str, tmp_path: Path) -> None:
    """Each shared setting has one resolved compose value, equal to the cloud's infra default."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    pairs = CLOUDS[cloud]["shared_defaults"]
    infra = tofu_defaults(tofu, cloud, sorted(pairs), tmp_path)
    environment = compose_environment()
    for variable, env_vars in pairs.items():
        for env_var in env_vars if isinstance(env_vars, tuple) else (env_vars,):
            values = {e.split("=", 1)[1] for e in environment if e.startswith(env_var + "=")}
            assert values == {infra[variable]}, (variable, env_var)


@pytest.mark.parametrize("cloud", sorted(name for name in CLOUDS if CLOUDS[name]["secret_names"]))
def test_secret_names_match_the_code(cloud: str, tmp_path: Path) -> None:
    """The secrets each cloud creates and grants are named as the receiver and the processor read them."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    expected = CLOUDS[cloud]["secret_names"]
    assert tofu_defaults(tofu, cloud, sorted(expected), tmp_path) == expected


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_infra_is_formatted(cloud: str) -> None:
    """tofu fmt reports nothing to change in infra/<cloud>; skipped when tofu is not installed."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    result = subprocess.run(
        [tofu, "fmt", "-check", "-recursive", str(INFRA / cloud)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, "run tofu fmt -recursive infra/%s: %s" % (cloud, result.stdout)



def run_plan(
    tofu: str, cloud: str, variables: dict[str, str], tmp_path: Path, tfvars: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Plan an empty module that declares infra/<cloud>/variables.tf, so tofu checks the inputs without prompting for a missing one."""
    shutil.copy(INFRA / cloud / "variables.tf", tmp_path / "variables.tf")
    arguments = [arg for name, value in variables.items() for arg in ("-var", "%s=%s" % (name, value))]
    if tfvars is not None:
        arguments += ["-var-file", str(tfvars)]
    return subprocess.run(
        [tofu, "plan", "-no-color", "-input=false", *arguments],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        check=False,
    )


def require_tofu() -> str:
    """Return the tofu binary, skipping the test when it is not installed."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    return tofu


INPUTS = [
    ("gcp", "project_id"),
    ("gcp", "region"),
    ("gcp/services", "project_id"),
    ("gcp/services", "region"),
    ("aws", "account_id"),
    ("aws", "region"),
]


@pytest.mark.parametrize("cloud, name", INPUTS)
def test_project_account_and_region_have_no_default(cloud: str, name: str, tmp_path: Path) -> None:
    """With every other input given and this one left out, tofu refuses to evaluate and names the missing variable."""
    tofu = require_tofu()
    others = {k: v for k, v in CLOUDS[cloud]["required_vars"].items() if k != name}
    result = run_plan(tofu, cloud, others, tmp_path)
    assert result.returncode != 0
    assert 'No value for required variable' in result.stderr and 'variable "%s"' % name in result.stderr


def test_firestore_location_follows_the_region_by_default(tmp_path: Path) -> None:
    """The Firestore location variable evaluates to null, so the region the deployer chose decides it."""
    tofu = require_tofu()
    defaults = tofu_defaults(tofu, "gcp", ["firestore_location"], tmp_path)
    assert defaults == {"firestore_location": "None"}


@pytest.mark.parametrize("cloud", ["gcp", "aws"])
def test_tfvars_example_is_a_placeholder_tofu_rejects(cloud: str, tmp_path: Path) -> None:
    """Loaded as is, the tfvars example fails the input validation of the project, the account and the region, so it cannot be applied unedited."""
    tofu = require_tofu()
    example = INFRA / cloud / "terraform.tfvars.example"
    other = tmp_path / "example.tfvars"
    other.write_text(example.read_text())
    result = run_plan(tofu, cloud, {}, tmp_path, other)
    assert result.returncode != 0
    assert "Invalid value for variable" in result.stderr


@pytest.mark.parametrize("workflow", ["deploy-gcp.yml", "plan-gcp.yml"])
def test_workflows_take_project_and_region_from_repository_variables(workflow: str) -> None:
    """The workflow environment hands tofu the project and the region from repository variables, with nothing written in the file."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())
    assert document["env"]["TF_VAR_project_id"] == "${{ vars.GCP_PROJECT_ID }}"
    assert document["env"]["TF_VAR_region"] == "${{ vars.GCP_REGION }}"


LOCKING_SUBCOMMANDS = {"init", "plan", "apply", "destroy", "import", "refresh", "taint", "untaint", "validate", "console"}
STATE_WRITING_SUBCOMMANDS = {"apply", "destroy", "import", "taint", "untaint", "refresh", "force-unlock", "state"}


def tofu_commands(workflow: dict) -> list[list[str]]:
    """Split every run step of a parsed workflow into shell commands and return those that invoke tofu, as argument lists."""
    commands = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            for line in step.get("run", "").splitlines():
                words = shlex.split(line, comments=True)
                for start, word in enumerate(words):
                    if word == "tofu":
                        commands.append(words[start:])
    return commands


def test_plan_workflow_takes_no_state_lock_and_writes_no_state() -> None:
    """The plan identity has no object write, so every tofu command that locks runs with -lock=false and none writes state."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / "plan-gcp.yml").read_text())
    commands = tofu_commands(document)
    subcommands = [next(word for word in command[1:] if not word.startswith("-")) for command in commands]
    assert {"init", "plan", "output"} <= set(subcommands)
    for command, subcommand in zip(commands, subcommands):
        assert subcommand not in STATE_WRITING_SUBCOMMANDS, command
        if subcommand in LOCKING_SUBCOMMANDS:
            assert "-lock=false" in command, command


def test_plan_workflow_runs_no_tofu_when_no_state_exists(tmp_path: Path) -> None:
    """With no state object in the bucket, every plan step skips cleanly and tofu, whose init would write an empty state, is never run."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / "plan-gcp.yml").read_text())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    called = tmp_path / "called"
    (bin_dir / "gcloud").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "tofu").write_text('#!/bin/sh\necho "$@" >> %s\n' % called)
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    env = {"PATH": "%s:/usr/bin:/bin" % bin_dir, "GCP_STATE_BUCKET": "bucket", "HEAD_SHA": "0123456789abcdef"}
    steps = [step["run"] for step in document["jobs"]["plan"]["steps"] if "run" in step]
    assert steps
    for run in steps:
        result = subprocess.run(["bash", "-e", "-c", run], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    assert not called.exists()


REGION_NAME = re.compile(
    r"\b(?:(?:us|europe|asia|australia|me|africa|northamerica|southamerica)-[a-z]+[0-9]+"
    r"|(?:us|eu|ap|sa|ca|me|af|il|mx|cn)(?:-gov)?-[a-z]+-[0-9])\b"
)
SCANNED_SUFFIXES = {".tf", ".sh", ".py"}


def region_free_files() -> list[Path]:
    """Return the infra scripts and modules and the deploy tests, the places where no region may be written; the documentation and the tfvars examples are not scanned."""
    roots = [INFRA, ROOT / "tests" / "deploy"]
    return sorted(
        path
        for root in roots
        for path in root.rglob("*")
        if path.is_file() and path.suffix in SCANNED_SUFFIXES and ".terraform" not in path.parts
    )


def string_values(node: object) -> list[str]:
    """Return every string, key or value, found anywhere in a parsed YAML document."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [text for key, value in node.items() for text in string_values(key) + string_values(value)]
    if isinstance(node, list):
        return [text for item in node for text in string_values(item)]
    return []


def test_region_scan_finds_the_expected_files() -> None:
    """The literal region scan reads the variables, the scripts, the modules and the deploy test, so it cannot pass on nothing."""
    names = {str(path.relative_to(ROOT)) for path in region_free_files()}
    assert {
        "infra/gcp/variables.tf",
        "infra/gcp/services/variables.tf",
        "infra/aws/variables.tf",
        "infra/gcp/bootstrap.sh",
        "infra/gcp/deploy/push_images.sh",
        "tests/deploy/test_smoke_gcp.py",
    } <= names
    assert any(name.startswith("infra/gcp/modules/") for name in names)
    assert any(name.startswith("infra/aws/modules/") for name in names)
    assert {path.name for path in (ROOT / ".github" / "workflows").glob("*.yml")} >= {"deploy-gcp.yml", "plan-gcp.yml"}


def test_region_name_matcher_knows_regions() -> None:
    """The matcher catches Google Cloud and AWS region names and not the words around them."""
    regions = (
        "us-west1",
        "europe-west4",
        "southamerica-east1",
        "sa-east-1",
        "us-east-1",
        "eu-central-1",
        "ap-southeast-2",
        "us-gov-west-1",
    )
    for region in regions:
        assert REGION_NAME.search("x = " + region), region
    for text in ("ecs-tasks.amazonaws.com", "us-west", "ed-arch-1", "TF_VAR_region", "test-region1", "xx-test-1"):
        assert not REGION_NAME.search(text), text


def test_no_literal_region_in_infra_scripts_and_deploy_tests() -> None:
    """No script, module or deploy test writes a region name; whoever deploys chooses it."""
    found = {
        "%s:%d" % (path.relative_to(ROOT), number): line.strip()
        for path in region_free_files()
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if REGION_NAME.search(line)
    }
    assert not found, "a region is chosen by whoever deploys, never written into the repository: %s" % found


@pytest.mark.parametrize("workflow", ["deploy-gcp.yml", "plan-gcp.yml"])
def test_no_literal_region_in_workflow_values(workflow: str) -> None:
    """No parsed key or value of a workflow, env or step script included, is a region name."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())
    found = [text for text in string_values(document) if REGION_NAME.search(text)]
    assert not found, "workflow %s writes a region: %s" % (workflow, found)


def run_bootstrap(arguments: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run infra/gcp/bootstrap.sh with a bare environment, so a missing input stops it before any gcloud call."""
    return subprocess.run(
        ["sh", str(INFRA / "gcp" / "bootstrap.sh"), *arguments],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], **environment},
        check=False,
    )


@pytest.mark.parametrize(
    "environment, arguments, missing, present",
    [
        ({}, [], ["PROJECT_ID", "REGION", "GITHUB_REPOSITORY"], []),
        ({"PROJECT_ID": "p", "GITHUB_REPOSITORY": "o/r"}, [], ["REGION"], ["PROJECT_ID", "GITHUB_REPOSITORY"]),
        ({"REGION": "r", "GITHUB_REPOSITORY": "o/r"}, [], ["PROJECT_ID"], ["REGION"]),
        ({"PROJECT_ID": "p", "REGION": "r"}, [], ["GITHUB_REPOSITORY"], ["PROJECT_ID", "REGION"]),
        ({"PROJECT_ID": "p", "GITHUB_REPOSITORY": "o/r"}, ["--region", ""], ["REGION"], ["PROJECT_ID"]),
    ],
)
def test_bootstrap_requires_project_region_and_repository(
    environment: dict[str, str], arguments: list[str], missing: list[str], present: list[str]
) -> None:
    """Without a project id, a region and a repository the bootstrap exits 2, naming each missing one and printing the usage."""
    result = run_bootstrap(arguments, environment)
    assert result.returncode == 2, result.stderr
    for name in missing:
        assert "bootstrap: %s is not set" % name in result.stderr
    for name in present:
        assert "bootstrap: %s is not set" % name not in result.stderr
    assert "usage:" in result.stderr


def test_bootstrap_rejects_unknown_arguments() -> None:
    """An unknown argument stops the bootstrap with the usage line."""
    result = run_bootstrap(["--zone", "x"], {})
    assert result.returncode == 2
    assert "unknown argument --zone" in result.stderr and "usage:" in result.stderr


def test_bootstrap_option_without_a_value_stops_with_the_usage() -> None:
    """An option given last, with no value, is an error that names it."""
    result = run_bootstrap(["--region"], {})
    assert result.returncode == 2
    assert "bootstrap: --region needs a value" in result.stderr and "usage:" in result.stderr


CROSS_CLOUD_DEFAULTS = {
    "pubsub_dead_letter_topic": "sqs_dead_letter_queue",
    "pubsub_max_delivery_attempts": "sqs_max_receive_count",
    "queue_age_alert_seconds": "queue_age_alarm_seconds",
}


def test_dead_letter_and_alert_defaults_match_across_clouds(tmp_path: Path) -> None:
    """Both clouds dead-letter a message after the same number of attempts, under the same name, and alert at the same queue age."""
    tofu = require_tofu()
    (tmp_path / "gcp").mkdir()
    (tmp_path / "aws").mkdir()
    gcp = tofu_defaults(tofu, "gcp", sorted(CROSS_CLOUD_DEFAULTS), tmp_path / "gcp")
    aws = tofu_defaults(tofu, "aws", sorted(CROSS_CLOUD_DEFAULTS.values()), tmp_path / "aws")
    for gcp_name, aws_name in CROSS_CLOUD_DEFAULTS.items():
        assert gcp[gcp_name] == aws[aws_name], (gcp_name, aws_name)
    assert aws["sqs_dead_letter_queue"] != "processer"


def compose_postgres_version() -> str:
    """Return the Postgres version of the compose postgres image, such as 18.6."""
    match = re.search(r"^\s*image:\s*postgres:([0-9]+\.[0-9]+)-", (ROOT / "docker-compose.yml").read_text(), re.MULTILINE)
    assert match, "docker-compose.yml has no postgres:<major>.<minor>-... image"
    return match.group(1)


def test_postgres_versions_match_compose(tmp_path: Path) -> None:
    """RDS runs the exact compose Postgres version, the database users task the same client image, Cloud SQL the same major."""
    tofu = require_tofu()
    version = compose_postgres_version()
    (tmp_path / "gcp").mkdir()
    (tmp_path / "aws").mkdir()
    aws = tofu_expressions(
        tofu,
        "aws",
        {"engine": "var.rds_postgres.engine_version", "client": "var.postgres_client_image"},
        tmp_path / "aws",
    )
    gcp = tofu_expressions(tofu, "gcp", {"database_version": "var.cloud_sql.database_version"}, tmp_path / "gcp")
    assert aws["engine"] == version
    assert re.fullmatch(r"public\.ecr\.aws/docker/library/postgres:%s-[a-z0-9.]+" % re.escape(version), aws["client"])
    compose_image = re.search(r"^\s*image:\s*(postgres:\S+)", (ROOT / "docker-compose.yml").read_text(), re.MULTILINE)
    assert aws["client"].endswith("/" + compose_image.group(1))
    assert gcp["database_version"] == "POSTGRES_%s" % version.split(".")[0]


def test_rds_engine_version_must_be_exact(tmp_path: Path) -> None:
    """A major-only RDS engine version, which RDS would resolve to any minor, is refused by the variable validation."""
    tofu = require_tofu()
    shutil.copy(INFRA / "aws" / "variables.tf", tmp_path / "variables.tf")
    result = subprocess.run(
        [tofu, "console", "-no-color", "-var", "account_id=123456789012", "-var", "region=xx-test-1", "-var", 'rds_postgres={engine_version = "18"}'],
        input="var.rds_postgres.engine_version",
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        check=False,
    )
    assert "exact RDS for PostgreSQL version" in result.stderr, result.stdout


TOFU_TESTS = INFRA.parent / "tests" / "infra" / "tofu"
TOFU_TEST_ROOTS = [
    ("aws", "aws_iam"),
    ("aws/services", "aws_services"),
    ("aws/migration", "aws_migration"),
    ("gcp", "gcp"),
    ("gcp/services", "gcp_services"),
]
ROLE_TRUST_DOCUMENTS = {
    "receiver": "assume_lambda",
    "processor": "assume_ecs_task",
    "scheduled": "assume_ecs_task",
    "reprocessor": "assume_ecs_task",
    "migrator": "assume_ecs_task",
    "ecs_execution": "assume_ecs_execution",
    "db_users_execution": "assume_ecs_execution",
    "scheduler": "assume_scheduler",
}


@pytest.fixture(scope="session")
def plugin_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a provider plugin cache shared by the tofu runs of the session, so each provider downloads once."""
    return tmp_path_factory.mktemp("tofu-plugins")


def stage_root(tofu: str, cloud: str, tmp_path: Path, plugin_cache: Path) -> dict[str, str]:
    """Copy infra/<cloud> into tmp_path with a local backend, initialize it and return the environment tofu runs in."""
    shutil.copytree(INFRA / cloud, tmp_path, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".terraform", "*.tfvars"))
    (tmp_path / "zz_backend_override.tf").write_text('terraform {\n  backend "local" {}\n}\n')
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TF_PLUGIN_CACHE_DIR": str(plugin_cache)}
    result = subprocess.run(
        [tofu, "init", "-no-color", "-input=false"], capture_output=True, text=True, cwd=tmp_path, env=environment, check=False
    )
    assert result.returncode == 0, "tofu init failed for infra/%s: %s" % (cloud, result.stderr)
    return environment


@pytest.mark.parametrize("cloud, suite", TOFU_TEST_ROOTS)
def test_tofu_policy_and_identity_suites_pass(cloud: str, suite: str, tmp_path: Path, plugin_cache: Path) -> None:
    """tofu test plans each root against a mocked provider and checks identities, trust and permission policies and scheduled_tasks.

    The suites in tests/infra/tofu assert on the evaluated configuration: the
    principals, conditions, actions and resources of every IAM policy document,
    the names of the identities on both clouds, and that the scheduled tasks run
    as their dedicated identity in the security group without Postgres.
    """
    tofu = require_tofu()
    environment = stage_root(tofu, cloud, tmp_path, plugin_cache)
    (tmp_path / "tests").mkdir()
    shutil.copy(TOFU_TESTS / (suite + ".tftest.hcl"), tmp_path / "tests" / (suite + ".tftest.hcl"))
    result = subprocess.run(
        [tofu, "test", "-no-color"], capture_output=True, text=True, cwd=tmp_path, env=environment, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_aws_roles_use_their_own_trust_policy(tmp_path: Path, plugin_cache: Path) -> None:
    """Each AWS role depends on the trust policy of the service that runs it, as tofu resolves the dependency graph."""
    tofu = require_tofu()
    environment = stage_root(tofu, "aws", tmp_path, plugin_cache)
    result = subprocess.run(
        [tofu, "graph", "-no-color", "-var", "account_id=123456789012", "-var", "region=xx-test-1"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=environment,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    edges = re.findall(r'"\[root\] aws_iam_role\.(\w+) \(expand\)" -> "\[root\] data\.aws_iam_policy_document\.(assume_\w+) \(expand\)"', result.stdout)
    assert {role: trust for role, trust in edges} == ROLE_TRUST_DOCUMENTS
    assert len(edges) == len(ROLE_TRUST_DOCUMENTS)


def test_receipt_index_projects_the_listed_fields_and_never_the_body() -> None:
    """The index moto/bootstrap.py creates, and the tests' tables use, projects exactly the non-key LISTED_FIELDS and store_version; infra/aws is held to the same list by aws_iam.tftest.hcl."""
    from lib.receipts import LISTED_FIELDS
    from receipt_index import INDEX_ATTRIBUTES

    keys = ("receipt_id", "status", "received_at")
    assert INDEX_ATTRIBUTES == [name for name in LISTED_FIELDS if name not in keys] + ["store_version"]
    assert "body" not in INDEX_ATTRIBUTES
