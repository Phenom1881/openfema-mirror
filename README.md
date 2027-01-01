# OpenFEMA Mirror

An independent, unofficial copy of FEMA's open data, kept by [DisasterData.IO](https://disasterdata.io). If FEMA takes a dataset down or quietly removes records, the last good copy is still here.

- **[STATUS.md](STATUS.md)** lists every file, with links to download it.
- **[CHANGES.md](CHANGES.md)** shows what FEMA added, edited and removed since the last copy.

## What It Keeps

| Set | What Is in It | How Often |
|---|---|---|
| Monthly set | Every OpenFEMA dataset except the three below, and the National Risk Index | 3rd of the month |
| Large datasets | Flood insurance policies, household registrations, IPAWS alerts | 10th of January, April, July and October |

Each run repeats three days later. The repeat only does work if FEMA was down the first time.

The newest copy of each file lives in Cloudflare R2. A dated copy of every version goes to the Internet Archive, so older versions are never lost.

## Setup

Everything happens in a browser.

### 1. Storage at Cloudflare

Use the account that runs disasterdata.io.

1. Go to **Storage & databases > R2 > Overview** and complete the checkout. The first 10 GB are free, but Cloudflare asks for a payment method.
2. Create a bucket named `openfema-mirror`.
3. Open the bucket, then **Settings > Custom Domains > Add**. Enter `mirror.disasterdata.io` and connect it.
4. Back on the R2 Overview page, copy the **Account ID** shown under Account Details.
5. Next to **API Tokens**, choose **Manage > Create Account API token**. Pick **Object Read & Write**, limit it to the `openfema-mirror` bucket, and create it. Copy the **Access Key ID** and **Secret Access Key** right away. The secret is shown only once.
6. Go to **Manage Account > Billing > Billable Usage** and create a budget alert for $1. The script also refuses to store more than 9 GB.

### 2. Dated Copies at the Internet Archive

The Archive shows the uploader's email address on every item, so do not use a personal one.

1. In Cloudflare, open **Email Routing** for disasterdata.io and create an address such as `archive@disasterdata.io` that forwards to your inbox. It is free.
2. Sign up at [archive.org](https://archive.org/account/signup) with that address.
3. Copy the two keys from [archive.org/account/s3.php](https://archive.org/account/s3.php).

The two keys only work as a pair, so copy both at the same time.

This part can wait. Until the keys are added, the mirror runs without dated copies, then catches up. To catch up right away, go to **Actions > Mirror FEMA Data > Run workflow** and choose **Internet Archive only**.

### 3. Secrets at GitHub

In this repository, go to **Settings > Secrets and variables > Actions** and add five repository secrets:

| Name | Where It Comes From |
|---|---|
| `R2_ACCOUNT_ID` | Step 1.4 |
| `R2_ACCESS_KEY_ID` | Step 1.5 |
| `R2_SECRET_ACCESS_KEY` | Step 1.5 |
| `IA_ACCESS_KEY` | Step 2.3 |
| `IA_SECRET_KEY` | Step 2.3 |

### 4. First Run

Go to **Actions > Mirror FEMA Data > Run workflow**.

1. Choose **Monthly set** and tick **Practice run**. This downloads and checks everything but saves nothing, and works even before the secrets are added. Allow half an hour.
2. Run **Monthly set** again without the tick. STATUS.md appears when it finishes.
3. Run **Large datasets**. FEMA's server is slow, so this takes several hours. Nothing needs to stay open. If STATUS.md then says a dataset is only partly copied, run it again. It carries on from where it stopped.

After that it runs by itself.

## When You Get an Alert

An alert arrives as an issue in this repository. GitHub emails it to everyone who watches the repository, and you watch your own unless you have turned that off. In every case the last good copy has not been touched.

| Alert | What It Means | What to Do |
|---|---|---|
| **held** | FEMA's new version lost more than 1 percent of its rows, or a column. It was archived with "held" in its name, but it did not replace the good copy. | If the loss is legitimate, run the workflow with the dataset's name in the **Accept** box, for example `HousingAssistanceOwners`. Otherwise do nothing. |
| **gone** | FEMA stopped listing the dataset, or its address answers "not found". | Nothing. The copy here is now the one to use. |
| **unread** | FEMA could not be read on either try. | Usually nothing. It tries again next month, or run the workflow to try now. |
| **records removed** | Records left Declaration Denials or Disaster Declarations Summaries, the two lists DisasterData.IO is built on. | Read the names in the alert. A missing denial usually means an appeal (see below). A missing declaration is unusual and worth a closer look. |

**The Internet Archive is not taking files.** This alert has its own title. It means some files have no dated copy, and it gives the Archive's reason. If the reason is the keys, the alert lists the steps to fix them. It comes at most once a month until every file has a dated copy. The newest copies in Cloudflare are not affected.

**Missing denials.** FEMA takes a denial off its list while the appeal is open. If the appeal fails, the denial comes back with a new decision date. If it succeeds, the denial never returns. Of the 14 denials that left the list between March and December 2026, 11 came back, two were later declared, and one was still under appeal. So check for an appeal before calling a missing denial a deletion.

**Failed runs.** A run that could not finish turns red and opens an issue titled "Mirror run failed". Follow its link and read the last line of the failed step. It says why: a key is missing or stopped working, storage is full, or FEMA's own list of datasets could not be reached. Nothing already saved is lost, and the next run carries on from there.

**Withdrawals.** If FEMA says it withdrew something because it could identify people, withdraw it here too: delete the file from the bucket, and ask the Internet Archive (info@archive.org) to remove the dated copies.

## Using the Files

Most files are Parquet, a compressed table format that Python, R and DuckDB read directly. For example, in DuckDB:

```sql
SELECT * FROM 'https://mirror.disasterdata.io/latest/DeclarationDenials_v1.parquet';
```

Flood policies and household registrations are split into one file per state. The IPAWS alerts are compressed text, one file per year and one alert per line (`.jsonl.zst`), which DuckDB also reads directly. The National Risk Index files are FEMA's own zip files.

FEMA offers the IPAWS archive as a single download too, but as of December 2026 it stops at 1.3 million of 4.9 million alerts without an error. The yearly files here are fetched a month at a time and checked against FEMA's own counts.

## Notice Required by FEMA

This product uses the Federal Emergency Management Agency's OpenFEMA API, but is not endorsed by FEMA. The Federal Government or FEMA cannot vouch for the data or analyses derived from these data after the data have been retrieved from the Agency's website(s).

Some datasets describe individual households or policies with identifying details removed. FEMA's terms do not allow using them to identify anyone, or to decide a person's rights or eligibility for benefits.

## Copyright

The code in this repository is copyright (c) 2026 DisasterData.IO. All rights reserved. FEMA's records are public and are not claimed here.
