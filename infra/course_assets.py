"""講座向けのロール不要CDKアセット格納先。AWSリソースの作成は別途実行する。"""
import os
import aws_cdk as cdk
from aws_cdk import aws_s3 as s3, aws_ecr as ecr, aws_iam as iam

QUALIFIER = "pjt04"
REGION = "ap-northeast-1"
STACK_NAME = "Pjt04AssetStaging"


class CourseAssetStack(cdk.Stack):
    def __init__(self, scope, construct_id, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        # 現在のStudent権限で作成するS3/ECRのみ。CDK用のIAMロールは作成しない。
        suffix = f"{self.account}-{self.region}"
        bucket = s3.Bucket(
            self, "Assets",
            bucket_name=f"cdk-{QUALIFIER}-assets-{suffix}",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        repository = ecr.Repository(
            self, "Images",
            repository_name=f"cdk-{QUALIFIER}-container-assets-{suffix}",
            image_tag_mutability=ecr.TagMutability.IMMUTABLE,
            encryption=ecr.RepositoryEncryption.AES_256,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )
        # AWS公式の同一アカウントLambdaイメージ取得用リポジトリポリシー。
        # 追加するのは専用リポジトリへの取得権限のみ。
        repository.add_to_resource_policy(iam.PolicyStatement(
            sid="LambdaECRImageRetrievalPolicy",
            principals=[iam.ServicePrincipal("lambda.amazonaws.com")],
            actions=["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
        ))
        cdk.CfnOutput(self, "AssetBucketName", value=bucket.bucket_name)
        cdk.CfnOutput(self, "ImageRepositoryName", value=repository.repository_name)


def main():
    app = cdk.App()
    CourseAssetStack(
        app, STACK_NAME,
        env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=REGION),
        # 格納先自身にはアセットがないため、既存認証を使うLegacy方式で合成する。
        synthesizer=cdk.LegacyStackSynthesizer(),
    )
    app.synth()


if __name__ == "__main__":
    main()
