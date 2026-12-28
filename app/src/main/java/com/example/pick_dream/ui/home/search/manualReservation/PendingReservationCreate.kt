package com.example.pick_dream.ui.home.search.manualReservation

import com.example.pick_dream.model.Reservation
import java.util.UUID

internal class PendingReservationCreate(private val uid: String, reservation: Reservation) {
    private val submitted = reservation.copy()
    val requestId: String = UUID.randomUUID().toString()

    fun retryId(currentUid: String, current: Reservation): String? =
        requestId.takeIf { currentUid == uid && current == submitted }
}
