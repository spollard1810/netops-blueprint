"""Git-reviewed operations for managed network devices."""


class Refused(ValueError):
    """A gate said no for a reason the operator must read. The message names objects and lines only (never
    credentials or raw device output), so `netops` prints it; every other exception prints only its type."""
