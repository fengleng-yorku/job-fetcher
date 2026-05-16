#!/bin/bash
# deploy_analyzer.sh - Package and deploy job_analyzer to AWS Lambda
# Usage: ./deploy_analyzer.sh <lambda-function-name>
# Example: ./deploy_analyzer.sh job_analyzer

set -e

FUNCTION_NAME=${1:-job_analyzer}
PACKAGE_DIR="package_analyzer"
ZIP_FILE="job_analyzer.zip"

echo "==> Cleaning up previous build..."
rm -rf $PACKAGE_DIR $ZIP_FILE

echo "==> Installing dependencies..."
pip install anthropic pymysql cryptography python-docx --target $PACKAGE_DIR --quiet

echo "==> Copying Lambda function..."
cp job_analyzer.py $PACKAGE_DIR/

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
