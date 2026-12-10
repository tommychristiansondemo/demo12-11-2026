#!/bin/bash
# Package src/ and push to both lambdas. Usage: ./deploy_code.sh
set -e
cd "$(dirname "$0")"; rm -rf build; mkdir build; cp src/*.py src/index.html build/
(cd build && python3 -c "import zipfile,glob;z=zipfile.ZipFile('../code.zip','w',zipfile.ZIP_DEFLATED);[z.write(f) for f in glob.glob('*')]")
for fn in trade-demo-scanner trade-demo-api; do
  aws lambda update-function-code --region us-west-2 --function-name $fn --zip-file fileb://code.zip --query LastModified --output text
  aws lambda wait function-updated --region us-west-2 --function-name $fn
done
