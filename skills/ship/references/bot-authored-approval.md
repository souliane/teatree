# Two identities on one repository

Spine: [`skills/ship/SKILL.md`](../SKILL.md) § "Two identities".

A bot account writes the merge request and a person's account approves it. The writer never approves:

- The **bot** never approves. It wrote the change, and approving your own work is not a review.
- The **approving person** never writes the merge request on such a repo. A forge refuses an approval from the author.

A gate that enforces either is correct. Its message names the identity that is wrong and the one to use.
