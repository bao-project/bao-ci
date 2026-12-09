# Bao CI utilities

This repository aims at centralizing the artifacts used for continuous
integration across all other repositories in the Bao Project. Its main goal is
to provide a consistent framework for running the code quality checks and tests
both in a developer's local machine, as well in a remote CI pipeline, in a
reproducible manner. It provides two main facilities:

- A [ci.mk](ci.mk) makefile, that defines how the tools used for the checks are
  invoked;
- A [docker container](docker/Dockerfile) definition which provides a
reproducible enviroment for running the checks.

Besides these two main pillars, the repository contains a number of configuration
and template files used by the tools and CI process in general.

Although we use GitHub Actions for the remote CI pipeline, all workflow steps
are rab in the docker container by calling the rules defined in makefile.

The following checks are provided:

- gitlint: checks commit messages follow the conventional commit style
- license-check: for checking source files contain an SPDX license identifier 
- pylint: python formatting and linting
- yamllint: yaml formatting and linting
- format: C formatting
- tidy and cppcheck: C static analysis
- misra: MISRA C checking
- asmfmt: assembly formatting

Besides the checks, the *plan* rule works out which platforms a change has to
be built and tested on (see [Building and testing only what
changed](#building-and-testing-only-what-changed)).

## Setting up CI in a repository

To make use of the facilities provided by this repository, first add it as a
submodule name *ci* in each project's top-level directory.

```bash
cd bao-project-repo
git submodule add git@github.com:bao-project/bao-ci.git ci
```

Then you should include *ci.mk* in your projects Makefile, preferably at the
very end, but it must be after your first rule definition. Before including
*ci.mk* you must define the `root_dir` variable with the of the project
top-level directory. Assuming the Makefile is located at the project's top-level
directory:

```make
root_dir:=$(realpath .)

all:

include ci/ci.mk
```

The makefile rules might also assume a number of standard predefined make
variables containing C toolchain definition such as `CPPFLAGS` or the target's
`CROSS_COMPILE` prefix.

Then you can add the CI predefined checks using Make's call syntax. For example
to run the static-analysis cppcheck tool on three C files:

```
$(call ci, cppcheck, file1.c file2.c file3.h)
```

Then you can invoke CI checks by running it as typical make target:

```
make cppcheck
```

If the checks are successful they will return 0, otherwise they'll return an
error code, as is typical of CLI tools.

Note that each instantiated check might offer one or more rules. For example,
when you instantiate the *format* rule:

```
$(call ci, format, file1.c file2.c file3.h)
```

You'll get a make target for checking if the formatting is correct and another
to apply the formatting:

```
make format-check # checks if the files are correctly formatted
make format # formats the files
```

Check [ci.mk](ci.mk) for more details on the available CI rules, its arguments
and how to invoke them.

### Global CI rule

By convention, repos using this CI infrastructure should also define a make
rule such that running `make ci` locally runs all rules necessary for that
repo, except rules related to the commits themselves such as gitlint.
For example, for a repo composed of a mix of C an Python sources:

```
ci: license pylint format-check tidy cppcheck misra
```

### Building and testing only what changed

For a project built for many platforms, the *plan* rule tells which of them a
change touches, so that only those are built and tested, on a developer's
machine and in the CI pipeline alike:

```
make plan              # the builds this branch needs, and why
make build-affected    # make each of them
make tests-affected    # run the tests of each platform to test
make plan BASE=v1.0.0  # compare against something other than origin/main
```

The change is the set of files that differ from `BASE`, uncommitted ones
included. [plan.py](plan.py) places each file by asking the project's own
build system what each platform is built from, so there is no list of paths
to keep up to date. A file it cannot place selects every platform. The
approach follows Zephyr's `scripts/ci/test_plan.py`.

The build system is asked through the `platform-info` rule, which
[ci.mk](ci.mk) provides. For the platform in `PLATFORM` it prints the
architecture, the folders the sources are taken from and the makefiles read,
from the variables `ARCH`, `src_dirs` and `MAKEFILE_LIST`. A project that
names the first two differently sets `plan_arch` and `plan_src_dirs`.

The project instantiates the rule with its platforms and the rules for the
files only it can place, such as its tests:

```make
plan_build_args:=CONFIG=null

$(call ci, plan, \
	--platforms qemu-aarch64-virt zcu104 \
	--rule 'tests/envs/{platform}.yaml=tests' \
	--rule 'tests/**=tests' \
	--fallback 'src/arch/{arch}/**=build' \
	--tested 'tests/envs/{platform}.yaml')
```

`plan_build_args` holds what a build needs besides `PLATFORM`. A project
with many platforms can name a few as its base ones, with the variants each
is built in:

```make
	--variants 'qemu-aarch64-virt: GIC_VERSION=GICV2|GICV3 CROSS_COMPILE=|clang'
```

`make plan SCOPE=base` then keeps to those, one build per combination, which
suits a pull request. Without it the plan has every platform the change
touches, and `ALL=y` every platform there is, which suit a nightly run.

A workflow gets the same plan as JSON with `JSON=y`, to lay out its jobs.
The format has a version and a JSON Schema, printed by `plan.py --schema`.

This repository has that workflow, [build.yml](.github/workflows/build.yml),
for a project to call from its own, which only sets the triggers:

```yaml
on:
  push:
    branches: [ main ]
  pull_request:

jobs:
  build:
    uses: bao-project/bao-ci/.github/workflows/build.yml@main
```

It runs one job for each build of the plan and a last one, `builds`, that
passes when all of them did, which is the check for a branch protection rule
to require. A pull request builds the base platforms it touches; one with the
label `build:all`, a scheduled run and a manual run build every platform.
The workflow is taken from the branch named after the `@`, and `plan.py`
from the project's `ci` submodule: the version of the plan's format is what
keeps the two in step, and the workflow stops when it does not know it.
`plan.py --help` describes the rules and the remaining options, and
[ci.mk](ci.mk) the variables that say how one platform is built and tested.

## Using the Docker Container

We provide a docker container with all the needed tools and dependencies for
building Bao, as well as running all the necessary CI rules, already installed.
It is used in GitHub Actions workflows to run all CI rules remotely. To use it
locally, please make sure you have [installed
docker](https://docs.docker.com/engine/install/).

We try to keep a docker hub image
[bao-project/bao:latest](https://hub.docker.com/repository/docker/baoproject/bao)
as updated as possible. Docker will automatically fetch it when you start the
container for the first time.

We provide a Makefile to ease running any command inside the container. For
example, if you want to run the format check in the container just:

```bash
make -C ci/docker format-check
```

You can also just invoke the container and work directly from its shell:

```bash
make -C ci/docker shell
```

Finally, if you prefer, you can build the container image locally by running:

```bash
make -C ci/docker build
```

In the case you want to use the locally built image, or just not want to fetch
the latest available docker image, when invoking the Makefile you should tell it
you want to use the local image and not fetch it automatically. This is also
useful when you don't have a network connection or just want to skip that step
to speed up the command. For example:

```bash
make -C ci/docker DOCKER_PULL=n format-check
```

---

**NOTE**

The provided Makefile always checks Docker Hub for an updated container
image. If you are not using it to start the container please make sure the
image is indeed up to date with the latest Dockefile either by pulling it
expliclity (i.e. `docker pull baoproject/bao:latest`) or by bulding it yourself
locally.

---

## Setting up GitHub Actions

When setting up GitHub Actions' workflows for you repo, each step should make
use of the docker container to run the CI rules instantiated in that repo's
Makefile as such:

```yaml
name: Bao Project example workflow

on:
  push:
    branches: [ main ]
  pull_request:
  workflow_dispatch:

jobs:
  example-ci-step:
    runs-on: ubuntu-latest
    container: baoproject/bao:latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: recursive
      - run: make <example-ci-check-target>
```

This repo also provides a [template for the base CI
Workflow](.github/workflows/templates/base.yml) that should be used by all C
language projects by copying it to the *.github/workflows* directory, and
adapting it to the repo's specific needs (e.g. target platform matrix). You
should settup any GitHub setting for your repository's Github Actions CI
pipeline according to the project's guidelines.
