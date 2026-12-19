"""The Daimonion host adapter: what runs on the owner's machine.

Nothing is imported here on purpose. The session-start hook runs this package
at the start of every session, and it should load only what that one job needs.
"""
