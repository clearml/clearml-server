#!/usr/bin/env python3
""" Create an onboarding (webserver tips) file, from multiple smaller files. """

from argparse import ArgumentParser, FileType
import json
import logging

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)

parser = ArgumentParser(description=__doc__)
parser.add_argument(
    "--input-file",
    type=FileType(),
    dest="input_files",
    help="Onboarding file. Multiple are expected.",
    action="append",
    required=True,
)
parser.add_argument(
    "--output-file", "-O", required=True, type=FileType("w"), help="Output JSON file"
)

try:
    args = parser.parse_args()
except Exception:
    logging.exception("Unable to work with input.")
    exit(1)

logging.info("Merging files %s", str(args.input_files))

output_json = {"onboarding": []}
try:
    for input_file in args.input_files:
        logging.info("Loading information from %s", str(input_file.name))
        parsed_input_file = json.load(input_file)
        logging.debug("File contains: %s", json.dumps(parsed_input_file, indent=2))
        output_json["onboarding"].extend(parsed_input_file["onboarding"])
except Exception:
    logging.exception("Failed merging files.")
    exit(1)

logging.info("Finished creating json.")
logging.debug("output_json: %s", json.dumps(output_json, indent=2))

try:
    json.dump(output_json, args.output_file, sort_keys=True, indent=2)
    logging.info("Dumped json data to %s", str(args.output_file.name))
except Exception:
    logging.exception("Unable to write output file.")
    exit(1)
