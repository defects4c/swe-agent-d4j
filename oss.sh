


sort -u bugs_114.txt | xargs -I {} -P 8 bash -c '
bug="$1"
for c in 10 20 30 50 80 100; do
    make run-single BUG="$bug" MODEL="openai/gpt-oss-120b" MAX_CYCLES="$c"
done
' _ {}





sort -u bugs_114.txt | xargs -I {} -P 8 bash -c '
bug="$1"
for c in 10 20 30 50 80 100; do
    make run-direct BUG="$bug" MODEL="openai/gpt-oss-120b" MAX_CYCLES="$c"
done
' _ {}



