# Compare two CSV files

From the project root, run the Office CLI with the original file first and the edited file second.

~~~powershell
python .\run_jarvis_office.py --compare-csv .\before.csv .\after.csv
~~~

The command reads the two selected files locally and writes one JSON object to standard output. It requires Python and does not start WPS or call a model. Each change includes the original header, row and column, and the exact old and new text. Row 1 is the first data record after the header. Columns start at 1, including columns with empty or duplicate names. Leading zeroes, formula-like strings and quoted line breaks are compared literally.

| Comparison status | Meaning |
| --- | --- |
| `identical_bytes` | Both files are valid CSV and their bytes match. |
| `identical_fields` | All headers and field text match, while the file bytes differ. |
| `different` | The output includes every changed field at its original coordinates. |
| `not_comparable` | A format, structure or size check failed. The output gives the reason. |

The first three statuses return exit code 0. An unreadable input or an incomplete comparison returns 1. Files must be local, comma-delimited UTF-8 CSV, with an optional BOM. Both must have the same header sequence and row count. Rows are compared by position. The bounds are 1 MiB per file, 10,000 data records, 256 columns, 65,536 characters per field, 1,000 changed fields and 1 MiB for the comparison result.

In the native DSH task history, select a completed task with one CSV input and one CSV output. Jarvis checks the stored copies against the task receipts and displays up to eight change locations. The history view keeps cell values out of the summary. The CLI includes those values in its local output.
