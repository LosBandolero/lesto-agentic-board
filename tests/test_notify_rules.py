"""The notification rules and the message text (TKT-231; design spec §3, §5 and calls 3, 6, 7). Pure: no server,
no database, no network."""
import sys
import unittest

from harness import ROOT

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lesto.notify.rules import decide, format_message, names_of  # noqa: E402

GREG = {"id": 1, "name": "Greg", "chat_id": "100", "enabled": True, "aliases": ["greg-cli", "Gregory"],
        "projects": ["BEE"], "cursor_seq": 0}


def event(etype, actor="Amy", project="BEE", principal="local", **data):
    ticket = {"key": f"{project}-41", "title": "Fix login on mobile", "status": "backlog", "type": "task",
              "priority": "medium", "assignee": None, "created_by": "Amy"}
    ticket.update(data.pop("ticket", {}))
    for gone in data.pop("without", ()):
        del ticket[gone]
    return {"id": "0a0a0a0a.7", "type": etype, "occurred_at": "2026-12-15T10:00:00Z", "project": project,
            "subject": {"type": "ticket", "key": ticket["key"]}, "actor": {"principal": principal, "agent": actor},
            "request_id": "r1", "data": {"ticket": ticket, **data}}


def comment(body="Which browser?", **kw):
    return event("comment.created", comment={"id": 5, "ticket": "BEE-41", "body": body,
                                             "author": {"principal": "local", "agent": kw.get("actor", "Amy")},
                                             "created_at": "2026-12-15T10:00:00Z"}, **kw)


class Rules(unittest.TestCase):
    def test_names_are_the_name_and_aliases_lower_cased(self):
        self.assertEqual(names_of(GREG), {"greg", "greg-cli", "gregory"})

    def test_created_and_assigned_to_person(self):
        self.assertEqual(decide(event("ticket.created", ticket={"assignee": "greg"}), GREG), "assigned")
        self.assertIsNone(decide(event("ticket.created", ticket={"assignee": "Maya"}), GREG))
        self.assertIsNone(decide(event("ticket.created"), GREG), "unassigned")

    def test_reassigned_to_person(self):
        e = event("ticket.updated", ticket={"assignee": "Greg"}, changes={"assignee": {"old": "Maya", "new": "Greg"}})
        self.assertEqual(decide(e, GREG), "assigned")
        away = event("ticket.updated", changes={"assignee": {"old": "Greg", "new": "Maya"}})
        self.assertIsNone(decide(away, GREG), "taken away from them: nothing")
        other = event("ticket.updated", ticket={"assignee": "Greg"}, changes={"title": {"old": "a", "new": "b"}})
        self.assertIsNone(decide(other, GREG), "still assigned to them, but this event changed something else")

    def test_comment_on_own_ticket_by_other(self):
        self.assertEqual(decide(comment(ticket={"created_by": "GREG"}), GREG), "comment")

    def test_comment_by_self_or_alias_is_silent(self):
        own = {"created_by": "Greg"}
        self.assertIsNone(decide(comment(ticket=own, actor="Greg"), GREG))
        self.assertIsNone(decide(comment(ticket=own, actor="GREG-CLI"), GREG), "an alias, any case")
        self.assertIsNone(decide(comment(ticket=own, actor=None, principal="gregory"), GREG), "the principal too")
        mine = event("ticket.created", actor="Greg", ticket={"assignee": "Greg", "created_by": "Greg"})
        self.assertIsNone(decide(mine, GREG), "assigning a ticket to yourself")

    def test_moved_own_ticket_by_other(self):
        e = event("ticket.moved", ticket={"created_by": "greg-cli", "status": "in_review"},
                  **{"from": "in_progress", "to": "in_review"})
        self.assertEqual(decide(e, GREG), "moved")
        self.assertIsNone(decide(event("ticket.moved", actor="Greg", ticket={"created_by": "Greg"}), GREG))

    def test_only_assignee_change_on_own_ticket_sends_nothing(self):
        e = event("ticket.updated", ticket={"created_by": "Greg", "assignee": "Maya"},
                  changes={"assignee": {"old": None, "new": "Maya"}})
        self.assertIsNone(decide(e, GREG))

    def test_ticket_by_stranger_commented_by_person_is_silent(self):
        self.assertIsNone(decide(comment(ticket={"created_by": "Stranger"}, actor="Greg"), GREG))
        self.assertIsNone(decide(comment(ticket={"created_by": "Stranger"}, actor="Amy"), GREG),
                         "nor when someone else comments on a stranger's ticket")

    def test_other_project_is_silent(self):
        self.assertIsNone(decide(event("ticket.created", project="LL", ticket={"assignee": "Greg"}), GREG))
        self.assertEqual(decide(event("ticket.created", ticket={"assignee": "Greg"}), dict(GREG, projects=["bee"])),
                         "assigned", "project keys compare without case")
        self.assertIsNone(decide(event("ticket.created", ticket={"assignee": "Greg"}), dict(GREG, projects=[])))

    def test_null_actor_notifies(self):
        e = event("ticket.created", actor=None, principal=None, ticket={"assignee": "Greg"})
        self.assertEqual(decide(e, GREG), "assigned")
        self.assertEqual(decide(comment(ticket={"created_by": "Greg"}, actor=None, principal=None), GREG), "comment")
        self.assertEqual(decide(comment(ticket={"created_by": "Greg"}, actor=None), GREG), "comment",
                         "the token-free principal `local` is nobody in particular")

    def test_precedence_assigned_over_moved(self):
        both = {"created_by": "Greg", "assignee": "Greg"}
        e = event("ticket.updated", ticket=both, changes={"assignee": {"old": None, "new": "Greg"}})
        self.assertEqual(decide(e, GREG), "assigned", "creator and new assignee: one message, the assignment")
        self.assertEqual(decide(event("ticket.moved", ticket=both), GREG), "moved")
        self.assertEqual(decide(comment(ticket=both), GREG), "comment")
        created = event("ticket.created", ticket={"assignee": "Greg", "created_by": "greg-cli"}, actor="Amy")
        self.assertEqual(decide(created, GREG), "assigned")

    def test_missing_created_by_uses_fallback_or_nothing(self):
        old = comment(without=("created_by",))
        self.assertIsNone(decide(old, GREG), "no creator known: no creator rule")
        self.assertEqual(decide(old, GREG, ticket_created_by="Greg"), "comment")
        self.assertIsNone(decide(old, GREG, ticket_created_by="Amy"))
        self.assertIsNone(decide(comment(ticket={"created_by": None}), GREG, ticket_created_by="Greg"),
                         "a summary that says nobody created it is believed")
        assigned = event("ticket.created", without=("created_by",), ticket={"assignee": "Greg"})
        self.assertEqual(decide(assigned, GREG), "assigned", "the assignment rule needs no creator")

    def test_other_events_and_shapes_are_silent(self):
        for etype in ("ticket.deleted", "project.updated", "release.created", "label.renamed"):
            self.assertIsNone(decide(event(etype, ticket={"created_by": "Greg", "assignee": "Greg"}), GREG), etype)
        bare = {"type": "ticket.moved", "project": "BEE", "actor": None, "data": {}}
        self.assertIsNone(decide(bare, GREG), "an event without a ticket summary")
        self.assertIsNone(decide({"type": "ticket.moved", "project": None, "data": None}, GREG))


class Message(unittest.TestCase):
    """TKT-233: `<Project name> · <KEY-N>`, one line saying what happened, the title, (the comment,) the link."""
    URL = "https://board.example"
    LABELS = {"backlog": "Backlog", "in_progress": "In Progress", "in_review": "In Review"}

    def test_assigned(self):
        e = event("ticket.created", ticket={"assignee": "Greg"})
        self.assertEqual(format_message("assigned", e, self.URL, project_name="Beehive"),
                         "Beehive · BEE-41\nAssigned to you by Amy\nFix login on mobile\n"
                         "https://board.example/#BEE")

    def test_comment(self):
        e = comment(ticket={"created_by": "Greg"})
        self.assertEqual(format_message("comment", e, self.URL + "/", project_name="Beehive"),
                         'Beehive · BEE-41\nNew comment from Amy\nFix login on mobile\n"Which browser?"\n'
                         "https://board.example/#BEE")

    def test_moved_uses_the_status_labels(self):
        e = event("ticket.moved", ticket={"created_by": "Greg"}, **{"from": "in_progress", "to": "in_review"})
        self.assertEqual(format_message("moved", e, self.URL, project_name="Beehive", status_labels=self.LABELS),
                         "Beehive · BEE-41\nStatus changed from In Progress to In Review by Amy\n"
                         "Fix login on mobile\nhttps://board.example/#BEE")

    def test_moved_falls_back_to_the_status_ids(self):
        e = event("ticket.moved", **{"from": "in_progress", "to": "qa_hold"})
        line = lambda **kw: format_message("moved", e, None, **kw).split("\n")[1]  # noqa: E731
        self.assertEqual(line(), "Status changed from in_progress to qa_hold by Amy", "no labels at all")
        self.assertEqual(line(status_labels=self.LABELS), "Status changed from In Progress to qa_hold by Amy",
                         "an id the workflow no longer has stays an id")
        self.assertEqual(line(status_labels={"in_progress": "", "qa_hold": None}),
                         "Status changed from in_progress to qa_hold by Amy", "an empty label is no label")
        self.assertEqual(line(status_labels={"in_progress": "In\nProgress ", "qa_hold": 7}),
                         "Status changed from In Progress to 7 by Amy", "a label stays on its line")
        e["data"]["from"] = None
        self.assertEqual(line(status_labels=self.LABELS), "Status changed to qa_hold by Amy")

    def test_project_name_with_odd_characters(self):
        e = event("ticket.created", ticket={"assignee": "Greg"})
        first = lambda name: format_message("assigned", e, None, project_name=name).split("\n")[0]  # noqa: E731
        odd = "*Bée* _hive_ <b>&</b> [x](y) · 蜂の巣 🐝"
        self.assertEqual(first(odd), odd + " · BEE-41",
                         "plain text: markup characters and any script pass through as they are")
        self.assertEqual(first("  Bee\nhive\t\r\n Ltd  "), "Bee hive Ltd · BEE-41", "always one line")
        text = format_message("assigned", e, self.URL, project_name="a\nb")
        self.assertEqual(len(text.split("\n")), 4, "a line break in the name adds no line")

    def test_missing_project_name_leaves_the_key(self):
        e = event("ticket.created", ticket={"assignee": "Greg"})
        for name in (None, "", "  \n "):
            self.assertEqual(format_message("assigned", e, None, project_name=name),
                             "BEE-41\nAssigned to you by Amy\nFix login on mobile")

    def test_message_is_plain_text_and_cuts_comment_at_300(self):
        body = "*bold* _it_ <b>x</b> [l](u) " + "y" * 400
        text = format_message("comment", comment(body=body, ticket={"created_by": "Greg"}), None)
        quoted = text.split("\n")[3]
        self.assertEqual(quoted, '"' + body[:300] + '…"')
        self.assertIn("*bold* _it_ <b>x</b> [l](u)", quoted, "markup characters pass through as they are")
        short = format_message("comment", comment(body="x" * 300, ticket={"created_by": "Greg"}), None)
        self.assertEqual(short.split("\n")[3], '"' + "x" * 300 + '"', "exactly 300 is not cut")
        padded = format_message("comment", comment(body="\n  hello \n", ticket={"created_by": "Greg"}), None)
        self.assertEqual(padded.split("\n")[3], '"hello"')

    def test_no_link_line_without_base_url(self):
        e = event("ticket.created", ticket={"assignee": "Greg"})
        want = "BEE-41\nAssigned to you by Amy\nFix login on mobile"
        self.assertEqual(format_message("assigned", e, None), want)
        self.assertEqual(format_message("assigned", e, ""), want)
        moved = event("ticket.moved", **{"from": "a", "to": "b"})
        self.assertEqual(format_message("moved", moved, None),
                         "BEE-41\nStatus changed from a to b by Amy\nFix login on mobile")
        self.assertEqual(format_message("comment", comment(), None),
                         'BEE-41\nNew comment from Amy\nFix login on mobile\n"Which browser?"')

    def test_the_link_is_the_projects_board(self):
        """The board has no ticket deep link (its hash is a project key only), so the link stays the project's."""
        e = event("ticket.moved", **{"from": "a", "to": "b"})
        for kind in ("assigned", "comment", "moved"):
            self.assertEqual(format_message(kind, e, self.URL, project_name="Beehive").split("\n")[-1],
                             "https://board.example/#BEE")

    def test_actor_falls_back_to_the_principal_then_someone(self):
        line = lambda e: format_message("assigned", e, None).split("\n")[1]  # noqa: E731
        e = event("ticket.created", actor=None, principal="ci-token", ticket={"assignee": "Greg"})
        self.assertEqual(line(e), "Assigned to you by ci-token")
        e = event("ticket.created", actor=None, principal=None, ticket={"assignee": "Greg"})
        self.assertEqual(line(e), "Assigned to you by someone")
        e = event("ticket.created", actor=None, principal="local", ticket={"assignee": "Greg"})
        self.assertEqual(line(e), "Assigned to you by someone", "`local` is not a name")

    def test_unknown_kind_is_an_error(self):
        with self.assertRaises(ValueError):
            format_message("deleted", event("ticket.deleted"), None)


if __name__ == "__main__":
    unittest.main()
