#!/usr/bin/env python3
import os

import aws_cdk as cdk

from course_assets import QUALIFIER, REGION
from stacks.infra_stack import InfraStack


app = cdk.App()
option = app.node.try_get_context("courseCliCredentials")
if option not in (None, False, True, "false", "true"):
    raise ValueError("courseCliCredentials must be true or false")
course = option is True or option == "true"
if course and app.node.try_get_context("enableLegacyGasCaller") in (True, "true"):
    raise ValueError("IAM user creation is prohibited in the course environment")
if course and app.node.try_get_context("includeReminderRule") in (True, "true"):
    raise ValueError("Use Scheduler or no schedule in the course environment")
kwargs = {"synthesizer": cdk.CliCredentialsStackSynthesizer(qualifier=QUALIFIER)} if course else {}
InfraStack(app, "InfraStack", env=cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION,
), **kwargs)

app.synth()
