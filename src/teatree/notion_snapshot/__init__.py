"""Capture Notion pages over time and diff the captures.

The Notion API exposes no page version history, so "what changed on this page
since <time>?" is answerable only against captures we took ourselves. This
package is that capture store plus the diff over it.
"""
