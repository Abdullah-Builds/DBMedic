import glob
import os
import re
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from pandas.errors import ParserError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

# Project root = parent of scripts folder
BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env from project root
load_dotenv(BASE_DIR / ".env")
# PostgreSQL configuration
DB_USER = os.getenv("POSTGRES_USER")
DB_PASSWORD = os.getenv("POSTGRES_PASSWORD")
DB_NAME = os.getenv("POSTGRES_DB")
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "5432"))

print("Database host:", DB_HOST)
print("Database port:", DB_PORT)
print("Database user:", DB_USER)
print("Database name:", DB_NAME)
# CSV configuration
CSV_FOLDER = os.getenv("CSV_FOLDER", "dataset")

CSV_FOLDER = BASE_DIR / CSV_FOLDER

DB_SCHEMA = os.getenv("DB_SCHEMA", "public")

# Verify folder exists
if not CSV_FOLDER.exists():
    raise FileNotFoundError(f"CSV folder not found: {CSV_FOLDER}")

# Find CSV files
csv_files = list(CSV_FOLDER.glob("*.csv"))

print(f"CSV folder: {CSV_FOLDER}")
print(f"CSV files found: {len(csv_files)}")

# Validate configuration
required = {
    "POSTGRES_USER": DB_USER,
    "POSTGRES_PASSWORD": DB_PASSWORD,
    "POSTGRES_DB": DB_NAME,
}

missing = [key for key, value in required.items() if not value]

if missing:
    raise ValueError(f"Missing environment variables: {missing}")


# Create PostgreSQL connection
db_url = URL.create(
    drivername="postgresql+psycopg2",
    username=DB_USER,
    password=DB_PASSWORD,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)

engine = create_engine(db_url, pool_pre_ping=True)


def clean_name(name):
    """Convert names into valid PostgreSQL identifiers."""
    name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    name = name.lower()

    if not name:
        name = "unnamed"

    if name[0].isdigit():
        name = "table_" + name

    # PostgreSQL identifier limit: 63 bytes
    return name[:63]


def load_csv_files():

    csv_files = glob.glob(os.path.join(CSV_FOLDER, "*.csv"))

    if not csv_files:
        print("No CSV files found.")
        return

    # Create schema if needed
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{DB_SCHEMA}"'))

    print(f"Found {len(csv_files)} CSV files.")

    for file_path in csv_files:

        filename = os.path.basename(file_path)
        table_name = clean_name(os.path.splitext(filename)[0])

        print(f"\nLoading: {filename}")

        try:
            df = pd.read_csv(file_path)

            # Clean column names
            df.columns = [clean_name(str(col)) for col in df.columns]

            if df.columns.duplicated().any():
                raise ValueError("Duplicate column names after normalization.")

            if len(df.columns) == 0:
                raise ValueError("CSV has no columns.")

            # Create table and insert records
            df.to_sql(
                name=table_name,
                con=engine,
                schema=DB_SCHEMA,
                if_exists="replace",
                index=False,
                chunksize=1000,
                method="multi",
            )

            print(f"Table: {DB_SCHEMA}.{table_name}")
            print(f"Rows loaded: {len(df)}")
            print("Status: SUCCESS")

        except (SQLAlchemyError, ParserError, OSError, ValueError) as error:
         print("Status: FAILED")
         print(f"Error: {error}")

    print("\nCSV import process completed.")


if __name__ == "__main__":
    try:
        load_csv_files()
    finally:
        engine.dispose()
