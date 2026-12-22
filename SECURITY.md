# Security policy

## Reporting a vulnerability

Please report security problems privately, never in a public issue, pull
request or discussion.

Use GitHub's private vulnerability reporting: open the repository's
**Security** tab and choose **Report a vulnerability**. Describe the problem,
the affected component (receiver, processor, reprocessor, infrastructure or
deploy workflows), and the steps that reproduce it. Leave out real tokens,
keys or personal data.

The maintainers answer in the advisory thread, agree on a fix and a disclosure
date with you, and credit you in the advisory unless you ask otherwise.

## Supported versions

Fixes land on the `dev` branch. There are no maintained release branches.

## Scope

ed-arch is a template that you deploy into your own cloud accounts. Problems in
the code, the infrastructure it defines (such as permissions broader than a
component needs) or the deploy workflows are in scope. The security of a
deployment you run, and of the cloud providers themselves, is not.
