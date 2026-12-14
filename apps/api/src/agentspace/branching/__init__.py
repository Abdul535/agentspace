"""Branching (ADR-054): a new chat that copies another's messages up to a point, with the files of that point.

`plan` decides where the branch starts and which snapshot tree its files come from, from saved rows alone.
`copy` is the `branch` run that copies those files from the source's workspace into the branch's.
"""
