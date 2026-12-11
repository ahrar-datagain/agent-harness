"""The account planner: one policy file (S14), usage readings as data, a pure planner and a read-only dry run.

This package plans and logs; it never switches an account, nudges a thread, refreshes a sign-in or writes to any
tool's state. Executing a plan is a separate runner's job.
"""
