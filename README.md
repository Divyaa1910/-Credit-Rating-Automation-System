# Credit Rating Agency Data Extraction & Reporting Automation System

## Overview

The **Credit Rating Agency Data Extraction & Reporting Automation System** is a Python-based automation pipeline developed to automate the extraction, validation, and reporting of company credit rating information from rating agency websites and PDF reports.

The system significantly reduces manual effort by automating the complete workflow—from company search to PDF processing, structured data extraction, validation, Excel report generation, and automated email delivery.

---

## Features

* Automated company search on credit rating agency websites
* Browser automation using Selenium WebDriver
* Automatic PDF discovery and downloading
* Financial table extraction from PDF reports
* Intelligent parsing of rating information
* Historical rating comparison
* Data validation and quality checks
* Structured Excel report generation
* Automated logging
* Email report delivery using SMTP
* Exception handling and retry mechanisms

---

## Workflow

Input Company List

↓

Website Automation (Selenium)

↓

Locate Company Profile

↓

Download Rating PDFs

↓

Extract Tables (pdfplumber)

↓

Parse & Clean Data

↓

Apply Business Validation Rules

↓

Generate Excel Report

↓

Send Report via Email

---

## Technologies Used

* Python
* Selenium
* Requests
* Pandas
* PDFPlumber
* OpenPyXL
* WebDriver Manager
* Regular Expressions (Regex)
* SMTP Email Automation

---

## Project Structure

```text
Credit-Rating-Automation-System/
│
├── rating_pipeline.py
├── requirements.txt
├── README.md
├── .gitignore
├── logs/
├── downloads/
└── output/
```

---

## Installation

Clone the repository

```bash
git clone https://github.com/Divyaa1910/Credit-Rating-Automation-System.git
```

Move into the project

```bash
cd Credit-Rating-Automation-System
```

Install dependencies

```bash
pip install -r requirements.txt
```

---

## Run the Project

```bash
python rating_pipeline.py
```

---

## Output

The system automatically generates:

* Structured Excel reports
* Validation summaries
* Execution logs
* Downloaded PDF records

---

## Key Functionalities

✔ Automated website navigation

✔ Dynamic PDF extraction

✔ Financial rating parsing

✔ Historical rating validation

✔ Data cleaning and normalization

✔ Report generation

✔ Email automation

✔ Logging and error handling

---

## Business Impact

* Reduced manual data extraction effort
* Improved reporting accuracy
* Faster processing of rating updates
* Automated report distribution
* Scalable automation pipeline for credit rating analysis

---

## Future Enhancements

* Multi-agency support
* OCR for scanned PDFs
* Dashboard using Streamlit
* Database integration
* REST API deployment
* Cloud deployment
* AI-based entity matching

---

## Author

**Divya Shinde**

B.Tech – Artificial Intelligence & Data Science

Data Analyst | AI & Automation Developer

GitHub: https://github.com/Divyaa1910
