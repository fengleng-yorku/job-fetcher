#!/bin/bash
# deploy.sh - Package and deploy job_fetcher to AWS Lambda
# Usage: ./deploy.sh <lambda-function-name>
# Example: ./deploy.sh job_fetcher

set -e

FUNCTION_NAME=${1:-job_fetcher}
PACKAGE_DIR="package"
ZIP_FILE="job_fetcher.zip"

echo "==> Cleaning up previous build..."
rm -rf $PACKAGE_DIR $ZIP_FILE

echo "==> Installing dependencies..."
pip install pymysql requests cryptography --target $PACKAGE_DIR --quiet

echo "==> Copying Lambda function..."
cp lambda_function.py $PACKAGE_DIR/

echo "==> Creating zip package..."
cd $PACKAGE_DIR
zip -r ../$ZIP_FILE . -x "*.pyc" -x "*/__pycache__/*" > /dev/null
cd ..

echo "==> Package size: $(du -sh $ZIP_FILE | cut -f1)"

echo "==> Deploying to Lambda: $FUNCTION_NAME..."
aws lambda update-function-code \
    --function-name $FUNCTION_NAME \
    --zip-file fileb://$ZIP_FILE \
    --region ca-central-1

echo "==> Done."