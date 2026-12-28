package com.example.pick_dream.ui.home.search.manualReservation

import com.example.pick_dream.model.Reservation
import java.util.UUID

internal class PendingReservationCreate(
    private val uid: String,
    reservation: Reservation,
    private val equipments: List<String> = emptyList()
) {
    private val submitted = reservation.copy()
    val requestId: String = UUID.randomUUID().toString()

    fun retryId(currentUid: String?, current: Reservation, selected: List<String> = emptyList()): String? =
        requestId.takeIf { currentUid == uid && current == submitted && selected == equipments }

    // The slot picker checks both times separately against the selected spinners.
    fun pendingSlot(currentUid: String?, details: Reservation, selected: List<String>): Reservation? {
        val candidate = details.copy(startTime = submitted.startTime, endTime = submitted.endTime)
        if (retryId(currentUid, candidate, selected) == null) return null
        return expectedReservation()
    }

    // The callable derives the owner and trims the event name.
    private fun expectedReservation() = submitted.copy(ownerUid = uid, eventName = submitted.eventName.trim())

    fun confirms(currentUid: String?, saved: Reservation): Boolean =
        currentUid == uid && saved.documentId.isNotBlank() &&
            saved.copy(documentId = "") == expectedReservation()
}
