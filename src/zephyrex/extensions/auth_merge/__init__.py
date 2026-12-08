# SPDX-License-Identifier: AGPL-3.0-or-later
"""auth_merge extension.

Records ``UserMergeModel`` audit rows for account-consolidation events
and re-homes the target account's team memberships onto the initiating
account.
"""
