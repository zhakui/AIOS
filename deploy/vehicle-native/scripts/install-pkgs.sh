#!/system/bin/sh
. /data/local/aios/env.sh
python3 -m pip install --no-index --find-links=/data/local/tmp/aios-wheels \
  jsonschema jsonschema-specifications referencing attrs typing-extensions pypdf \
  setuptools wheel
echo PIP_DEPS_EXIT=$?
python3 -m pip install --no-index --find-links=/data/local/tmp/aios-wheels vehicle-aios
echo PIP_AIOS_EXIT=$?
python3 -c "import aios, jsonschema, pypdf, cryptography; print('IMPORT_OK', aios.__name__)"
echo IMPORT_EXIT=$?
