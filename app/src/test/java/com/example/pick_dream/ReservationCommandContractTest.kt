package com.example.pick_dream

import com.example.pick_dream.model.Reservation
import com.example.pick_dream.repository.RepositoryErrorKind
import com.example.pick_dream.repository.RepositoryResult
import com.example.pick_dream.ui.home.reservation.ReservationCommandClient
import com.example.pick_dream.ui.home.reservation.cancelledReservationIdFromMutationResponse
import com.example.pick_dream.ui.home.reservation.reservationCommandErrorKind
import com.example.pick_dream.ui.home.reservation.reservationCommandUserMessage
import com.example.pick_dream.ui.home.reservation.reservationCreateResult
import com.example.pick_dream.ui.home.reservation.reservationFromMutationResponse
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ReservationCommandContractTest {

    @Test
    fun createPayload_usesServerAuthoritativeIdentityAndPreservesTimeStrings() {
        val reservation = Reservation(
            documentId = "client-doc-id",
            ownerUid = "spoofed-owner",
            userID = "spoofed-user",
            roomID = "7202",
            eventName = "Study",
            eventDescription = "Algorithms",
            eventTarget = "Team",
            eventParticipants = 4,
            startTime = "2026-07-19 13:00",
            endTime = "2026-07-19 14:30",
            status = "confirmed"
        )

        val payload = ReservationCommandClient.createReservationPayload(reservation, "request-1")
        val data = payload["reservation"] as Map<*, *>

        assertEquals("create", payload["operation"])
        assertEquals("request-1", payload["requestId"])
        assertEquals("2026-07-19 13:00", data["startTime"])
        assertEquals("2026-07-19 14:30", data["endTime"])
        assertFalse(data.containsKey("documentId"))
        assertFalse(data.containsKey("ownerUid"))
        assertFalse(data.containsKey("userID"))
    }

    @Test
    fun cancelPayload_usesCanonicalOperationAndReservationId() {
        val payload = ReservationCommandClient.cancelReservationPayload("reservation-123", "request-2")

        assertEquals(
            mapOf(
                "operation" to "cancel",
                "requestId" to "request-2",
                "reservationId" to "reservation-123"
            ),
            payload
        )
    }

    @Test
    fun responseParser_readsPersistedReservationIncludingDocumentId() {
        val response = mapOf(
            "operation" to "create",
            "reservation" to mapOf(
                "documentId" to "reservation-123",
                "ownerUid" to "server-owner",
                "userID" to "20201234",
                "roomID" to "7202",
                "eventName" to "Study",
                "eventDescription" to "Algorithms",
                "eventTarget" to "Team",
                "eventParticipants" to 4L,
                "startTime" to "2026-07-19 13:00",
                "endTime" to "2026-07-19 14:30",
                "status" to "confirmed"
            )
        )

        val parsed = reservationFromMutationResponse(response)

        assertEquals("reservation-123", parsed?.documentId)
        assertEquals("server-owner", parsed?.ownerUid)
        assertEquals("20201234", parsed?.userID)
        assertEquals("2026-07-19 13:00", parsed?.startTime)
        assertEquals("2026-07-19 14:30", parsed?.endTime)
        assertEquals(4, parsed?.eventParticipants)
    }

    @Test
    fun responseParser_rejectsReservationWithoutPersistedDocumentId() {
        assertNull(reservationFromMutationResponse(mapOf("reservation" to mapOf("roomID" to "7202"))))
    }

    @Test
    fun staleReceiptCannotTurnARejectionIntoACreatedReservation() {
        val receipt = mapOf("reservation" to mapOf("documentId" to "old"))
        assertNull(reservationFromMutationResponse(receipt + ("ok" to false)))
        assertNull(reservationFromMutationResponse(receipt + ("operation" to "change")))
        val rejected = reservationCreateResult(receipt + ("ok" to false)) as RepositoryResult.Error
        assertEquals(RepositoryErrorKind.DATA, rejected.failure.kind)
        val unreadable = reservationCreateResult(null) as RepositoryResult.Error
        assertEquals(RepositoryErrorKind.UNKNOWN, unreadable.failure.kind)
        for ((code, message) in listOf(
            "NOT_FOUND" to "이미 취소되었거나 거절된 예약입니다.",
            "FAILED_PRECONDITION" to "예약이 변경되었습니다. 내 예약에서 확인해 주세요."
        )) {
            assertEquals(RepositoryErrorKind.DATA, reservationCommandErrorKind(code))
            assertEquals(message, reservationCommandUserMessage(code, message))
        }
    }

    @Test
    fun cancelResponse_returnsServerConfirmedReservationId() {
        assertEquals(
            "reservation-123",
            cancelledReservationIdFromMutationResponse(
                mapOf("operation" to "cancel", "reservationId" to "reservation-123")
            )
        )
    }

    @Test
    fun callableCodes_mapToRepositoryFailureKinds() {
        assertEquals(
            RepositoryErrorKind.AUTHENTICATION,
            reservationCommandErrorKind("UNAUTHENTICATED")
        )
        assertEquals(
            RepositoryErrorKind.PERMISSION,
            reservationCommandErrorKind("PERMISSION_DENIED")
        )
        assertEquals(
            RepositoryErrorKind.NETWORK,
            reservationCommandErrorKind("UNAVAILABLE")
        )
        assertEquals(
            RepositoryErrorKind.DATA,
            reservationCommandErrorKind("FAILED_PRECONDITION")
        )
        assertEquals(RepositoryErrorKind.UNKNOWN, reservationCommandErrorKind(null))
        assertTrue(
            reservationCommandErrorKind("INTERNAL") ==
                RepositoryErrorKind.UNKNOWN
        )
        assertEquals(
            "해당 시간에 이미 예약이 있습니다.",
            reservationCommandUserMessage(
                "ALREADY_EXISTS",
                "해당 시간에 이미 예약이 있습니다."
            )
        )
        assertNull(reservationCommandUserMessage("INTERNAL", "internal details"))
    }
}
