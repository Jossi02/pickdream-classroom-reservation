package com.example.pick_dream

import com.example.pick_dream.model.Reservation
import com.example.pick_dream.ui.home.search.manualReservation.ManualReservationSlotValidation
import com.example.pick_dream.ui.home.search.manualReservation.ManualReservationValidator
import com.example.pick_dream.ui.home.search.manualReservation.PendingReservationCreate
import com.example.pick_dream.util.ReservationTimeUtils
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ManualReservationValidatorTest {
    private val details = Reservation(
        userID = "student", roomID = "7202", eventName = " 스터디 ",
        eventDescription = "목적", eventTarget = "학생", eventParticipants = 3
    )

    private fun booking(year: Int) = details.copy(
        startTime = ReservationTimeUtils.toReservationTimeString(year, 7, 12, 13, 0),
        endTime = ReservationTimeUtils.toReservationTimeString(year, 7, 12, 15, 0)
    )

    @Test
    fun backAfterLostResponseOnlyRechecksTheSamePendingBookingEvenAfterStart() {
        for (year in listOf(2099, 2020)) {
            val submitted = booking(year)
            val pending = PendingReservationCreate("uid", submitted)
            val saved = submitted.copy(documentId = "saved", ownerUid = "uid", eventName = "스터디")
            val retry = pending.pendingSlot("uid", details, emptyList())
            fun slot(existing: List<Reservation>?, candidate: Reservation? = retry, minute: Int = 0) =
                ManualReservationValidator.validateSlot(year, 7, 12, 13, minute, 15, 0, existing, candidate)

            assertEquals(ManualReservationSlotValidation.Recheck, slot(listOf(saved)))
            assertEquals(ManualReservationSlotValidation.Loading, slot(null))
            assertTrue(slot(listOf(saved), null) is ManualReservationSlotValidation.Invalid)
            assertTrue(slot(listOf(saved), minute = 10) is ManualReservationSlotValidation.Invalid)
            val other = saved.copy(documentId = "other", ownerUid = "other-uid")
            assertTrue(slot(listOf(other)) is ManualReservationSlotValidation.Invalid)
            assertTrue(slot(listOf(saved, other)) is ManualReservationSlotValidation.Invalid)
            assertTrue(slot(listOf(saved.copy(eventParticipants = 4))) is ManualReservationSlotValidation.Invalid)
            assertTrue(pending.confirms("uid", saved))
            assertFalse(pending.confirms("uid", other))
            assertFalse(pending.confirms("other-uid", saved))
            assertFalse(pending.confirms("uid", saved.copy(status = "취소")))
            assertFalse(pending.confirms("uid", saved.copy(roomID = "4101")))
        }
    }

    @Test
    fun restoredFormMustMatchAccountStudentRoomDetailsAndEquipment() {
        val equipment = listOf("마이크")
        val pending = PendingReservationCreate("uid", booking(2099), equipment)
        assertNull(pending.pendingSlot(null, details, equipment))
        assertNull(pending.pendingSlot("other", details, equipment))
        assertNull(pending.pendingSlot("uid", details, emptyList()))
        assertNull(pending.retryId("uid", booking(2099), emptyList()))
        for (changed in listOf(
            details.copy(roomID = "4101"), details.copy(userID = "other"),
            details.copy(eventName = "변경"), details.copy(eventDescription = "변경"),
            details.copy(eventTarget = "변경"), details.copy(eventParticipants = 4)
        )) {
            assertNull(pending.pendingSlot("uid", changed, equipment))
        }
    }

    @Test
    fun onlyAnUnchangedRequestFromTheSameAccountCanReplay() {
        val booking = Reservation(userID = "student", roomID = "7202", eventName = "study")
        val pending = PendingReservationCreate("uid", booking)
        assertEquals(pending.requestId, pending.retryId("uid", booking.copy()))
        assertEquals(null, pending.retryId("other", booking))
        assertEquals(null, pending.retryId("uid", booking.copy(userID = "other")))
        assertEquals(null, pending.retryId("uid", booking.copy(eventName = "changed")))
    }

    @Test
    fun futureAvailableSlotIsReady() {
        val result = ManualReservationValidator.validateSlot(
            year = 2099,
            month = 7,
            day = 12,
            startHour = 13,
            startMinute = 0,
            endHour = 15,
            endMinute = 0,
            existingReservations = emptyList()
        )

        assertTrue(result is ManualReservationSlotValidation.Ready)
    }

    @Test
    fun overlappingSlotIsRejected() {
        val existing = Reservation(
            roomID = "7202",
            startTime = ReservationTimeUtils.toReservationTimeString(2099, 7, 12, 13, 0),
            endTime = ReservationTimeUtils.toReservationTimeString(2099, 7, 12, 15, 0)
        )

        val result = ManualReservationValidator.validateSlot(
            year = 2099,
            month = 7,
            day = 12,
            startHour = 14,
            startMinute = 0,
            endHour = 16,
            endMinute = 0,
            existingReservations = listOf(existing)
        )

        assertEquals(
            "이미 예약된 시간입니다",
            (result as ManualReservationSlotValidation.Invalid).message
        )
    }

    @Test
    fun invalidOrOverCapacityDetailsAreRejected() {
        assertEquals(
            "행사명, 목적, 인원수, 참여대상을 모두 입력해주세요.",
            ManualReservationValidator.validateDetails("", "목적", "학생", 3, 30)
        )
        assertEquals(
            "최대 수용 인원(30명)을 초과할 수 없습니다.",
            ManualReservationValidator.validateDetails("행사", "목적", "학생", 31, 30)
        )
    }
}
