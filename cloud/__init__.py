"""Cloud adapters behind the interfaces of lib.receipts and lib.messaging, shared by the receiver and the processor.

lib/ holds the interfaces and uses only the standard library; the adapters need
each backend's client library, so they live here, one subpackage per cloud
(cloud.gcp for Firestore and Pub/Sub, cloud.aws for DynamoDB, SNS and SQS, and
the Secrets Manager reader both services use on AWS). cloud.selection picks
the backend from the RECEIPT_STORE and MESSAGING settings at startup. Both
service images install both client libraries and copy this package next to
lib/, so one image runs on either cloud.
"""
