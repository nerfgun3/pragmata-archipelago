"""The recorded AP receipt a grant is bound to.

:class:`ReceiptSnapshot` is an immutable copy of one recorded receipt (list index,
item, location, sender, flags) together with the journal identity it was recorded
under. ``bridge.grant_binding`` stores its canonical ``binding_segment`` in the
journal so a later read can detect any drift of the receipt or of the identity.
"""

from __future__ import annotations

from dataclasses import dataclass

from .journal import Identity, JournalError

__all__ = ["ReceiptBindingError", "ReceiptSnapshot", "framed_field"]

# Domain tag of the snapshot's binding segment. The segment is stored in the journal
# (gb_binding_segment), so the string must not change.
_LABEL_SCHEME = "pragmata.receiptlabel.v1"


class ReceiptBindingError(JournalError):
    """A receipt/identity snapshot or binding is missing, mistyped, or malformed."""


@dataclass(frozen=True)
class ReceiptSnapshot:
    """An immutable snapshot of one recorded receipt plus the bound journal identity.

    A later re-read captures the same fields again and any drift is refused. The identity includes the
    advisory ``save_attestation`` even though :meth:`bridge.journal.Identity.key_tuple` leaves it out, so a
    changed attestation at re-read time is refused too.
    """

    # The server list index is the one-shot key.
    receipt_idx: int
    item_id: int
    location_id: int
    sender_player: int
    flags: int
    schema_version: int
    game: str
    seed: str
    team: int
    slot: str
    save_attestation: str | None

    def identity(self) -> Identity:
        """Reconstruct the :class:`bridge.journal.Identity` this snapshot carries."""
        return Identity(
            schema_version=self.schema_version,
            game=self.game,
            seed=self.seed,
            team=self.team,
            slot=self.slot,
            save_attestation=self.save_attestation,
        )

    def binding_segment(self) -> str:
        """A canonical, length-framed, injective encoding of the whole snapshot.

        Fields are framed with their UTF-8 byte length so no content can shift a boundary.
        """
        parts = [
            _LABEL_SCHEME,
            f"|idx={self.receipt_idx}",
            f"|item={self.item_id}",
            f"|loc={self.location_id}",
            f"|snd={self.sender_player}",
            f"|flg={self.flags}",
            f"|sv={self.schema_version}",
            framed_field("game", self.game),
            framed_field("seed", self.seed),
            f"|team={self.team}",
            framed_field("slot", self.slot),
            # None and a present string, or two different strings, must encode differently.
            "|att=" + ("\x00none" if self.save_attestation is None
                       else framed_field("att", self.save_attestation)),
        ]
        return "".join(parts)


def framed_field(name: str, value: str) -> str:
    """One length-framed field, ``|<name>:<byte-length>:<value>`` (UTF-8 byte length)."""
    return f"|{name}:{len(value.encode('utf-8'))}:{value}"
